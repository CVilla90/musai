"""The charts under a chat answer, worked out here from the grades MUS+AI has.

The model only picks which one (`tools.show_chart`); every number, name and color comes from the database, so a
chart can't disagree with the Gradebook page. What is built here is plain data, kept with the answer and drawn by
`musai/web/charts.py`, closed until the professor opens it.
"""

from musai import i18n

#: How many fit under one answer.
MOST = 3
#: `(from, words)` on a 0-100 scale; partial grades are shown from 0 to 10.
BANDS = (0, 50, 60, 70, 80, 90)

WORDS = (
    "Show chart", "Hide chart", "Data", "Students", "Average",
    "{minimum} or more", "Below {minimum}", "No grade yet",
    "{what}: students with {minimum} or more", "{what}: grade distribution",
    "{group}: average in each partial", "{what}: average of each activity", "{what}: students with {minimum} or more in each group",
    "{count} of {total}", "Average {value}", "Passing grade: {minimum}",
)


def number(value: float) -> str:
    return f"{value:.1f}".rstrip("0").rstrip(".")


def _spec(kind: str, lang: str, title: str, headline: str, counted: str, labels, values, tones=None, **more) -> dict:
    def t(text):
        return i18n.translate(text, lang)

    return {"type": kind, "title": title, "headline": headline, "labels": labels,
            "datasets": [{"label": counted, "data": values}], "tones": tones or ["one"] * len(labels),
            "words": {"show": t("Show chart"), "hide": t("Hide chart"), "data": t("Data")}, **more}


def _least(minimum: float, percent: bool) -> str:
    """The passing mark in the professor's words: "7", or "70%" when they said it, or an activity has it, in percent."""
    return f"{number(minimum)}%" if percent else number(minimum / 10)


def passing(what: str, scores: list[float], enrolled: int, minimum: float, *, percent: bool, lang: str) -> dict:
    """How many reached `minimum`. Scores and minimum from 0 to 100."""
    least = _least(minimum, percent)
    reached = sum(score >= minimum for score in scores)
    parts = [("{minimum} or more", reached, "one"), ("Below {minimum}", len(scores) - reached, "two"),
             ("No grade yet", max(0, enrolled - len(scores)), "none")]
    parts = [part for part in parts if part[1] or part[2] != "none"]
    return _spec("pie", lang, i18n.translate("{what}: students with {minimum} or more", lang, what=what, minimum=least),
                 i18n.translate("{count} of {total}", lang, count=reached, total=len(scores)), i18n.translate("Students", lang),
                 [i18n.translate(text, lang, minimum=least) for text, _, _ in parts],
                 [count for _, count, _ in parts], [tone for *_, tone in parts],
                 center=f"{round(100 * reached / len(scores))}%")


def distribution(what: str, scores: list[float], minimum: float, *, percent: bool, lang: str) -> dict:
    """How many students are in each band of grades."""
    counts, labels, tones = [], [], []
    split = minimum in BANDS  # a passing mark inside a band can't color it
    for index, start in enumerate(BANDS):
        end = BANDS[index + 1] if index + 1 < len(BANDS) else 100
        counts.append(sum(start <= score and (score < end or end == 100) for score in scores))
        top = end if end == 100 else end - 1
        labels.append(f"{start}–{top}%" if percent else f"{start // 10}–{number(end / 10 if end == 100 else end / 10 - .1)}")
        tones.append("two" if split and start < minimum else "one")
    least = _least(minimum, percent)
    legend = [["one", i18n.translate("{minimum} or more", lang, minimum=least)],
              ["two", i18n.translate("Below {minimum}", lang, minimum=least)]] if split else []
    mean = sum(scores) / len(scores)
    return _spec("columns", lang, i18n.translate("{what}: grade distribution", lang, what=what),
                 i18n.translate("Average {value}", lang, value=f"{number(mean)}%" if percent else number(mean / 10)),
                 i18n.translate("Students", lang), labels, counts, tones, legend=legend)


def partials(group: str, means: list[tuple[str, float]], minimum: float, *, lang: str) -> dict:
    """The group's average in each partial, from 0 to 10."""
    return _spec("columns", lang, i18n.translate("{group}: average in each partial", lang, group=group),
                 " → ".join(number(mean) for _, mean in means), i18n.translate("Average", lang),
                 [name for name, _ in means], [round(mean, 1) for _, mean in means], top=10,
                 mark=[minimum, i18n.translate("Passing grade: {minimum}", lang, minimum=number(minimum))])


def activities(what: str, means: list[tuple[str, float]], *, lang: str) -> dict:
    """The average of each activity, from 0 to 100."""
    return _spec("rows", lang, i18n.translate("{what}: average of each activity", lang, what=what), "",
                 i18n.translate("Average", lang), [name for name, _ in means], [round(mean, 1) for _, mean in means], top=100, unit="%")


def groups(what: str, shares: list[tuple[str, int, int]], minimum: float, *, percent: bool, lang: str) -> dict:
    """The share of students at `minimum` or more in each group: `(group, how many, of how many)`."""
    return _spec("rows", lang, i18n.translate("{what}: students with {minimum} or more in each group", lang, what=what,
                                              minimum=_least(minimum, percent)), "", i18n.translate("Students", lang),
                 [group for group, _, _ in shares], [round(100 * reached / total) for _, reached, total in shares], top=100, unit="%")
