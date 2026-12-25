"""Which tab belongs to which period — and the guess that pre-fills it.

The owner's rule, in his words: *"everything in Exam 1 tab and before is part of the partial 1;
everything between exam 1 and in exam 2 is partial 2"*. So the boundaries are **cut points
between tabs**, not dates attached to names. That distinction is the whole reason this file
generalizes: 1-LED-A is a master template destined for every professor in the academia
(HANDOFF, *THE ACTUAL GOAL*), and a colleague's tabs will not be named the same.

Three rails on the guess:

1. **The guess never picks a date.** It picks a *period*; `periods.py` owns the arithmetic.
   Same split as the course builder, where the model emits block JSON and never HTML.
2. **The guess is always a pre-fill the professor confirms.** A wrong cut moves twenty
   activities into the wrong partial, and `Activity.partial_id` feeds the grade engine — so a
   silent misclassification would surface as a wrong grade, not as a wrong date.
3. **A tab Moodle already hides is skipped whatever it is called.** the owner's *"Other
   resources"* is a deprecation bank; its 9 quizzes must never be dated. The hidden flag is a
   measurement, the name is a heuristic, so the measurement wins.

**Tabs that say their period** (December 25, 2026): "Partial 2" with Week 6 to Week 10 after it. The name is
worth more than a cut, so the tabs that follow a "Partial N" belong to it until the next one, and a welcome or
a library belongs to no period (`_named_periods`). The owner's template has no such names and keeps the cuts.

No AI here yet, deliberately. All seven of the owner's 2026-2 courses were restored from three
`.mbz` backups, so their tab names are identical and the deterministic pass resolves them
outright. The AI fallback is worth building the first time a real course fails to classify —
`TabMap.needs_review` is where it plugs in.
"""

from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Sequence
import re
import unicodedata

KIND_PERIOD = "period"            # ordinary teaching content, dated from its period
KIND_ALWAYS_OPEN = "always_open"  # no dates at all — the exploratory/placement exam
KIND_MAKEUP = "makeup"            # after every period ends
KIND_SKIP = "skip"                # a bank of deprecated material — never touched

SLOT_CONTENT = "content"          # available for the whole period
SLOT_EXAM = "exam"                # available only in the period's last week

# Order matters: "Make-up Exam" and "Exploratory Exam" both contain "exam", so the special
# patterns must be tried before the exam pattern or every special becomes a cut point.
_MAKEUP = re.compile(r"make\s*-?\s*up|recuperaci|extraordinar|regulariza", re.I)
_ALWAYS_OPEN = re.compile(r"explorator|diagnostic|colocaci|placement|nivelaci", re.I)
_BANK = re.compile(r"other resources|otros recursos|banco|bank|repositor|archivad", re.I)
_EXAM = re.compile(r"\bexams?\b|\bexamen(es)?\b|midterm|\bparcial\b|\bprueba\b|\btest\b", re.I)


_NUMBERS = {"1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6,
            "one": 1, "two": 2, "three": 3, "four": 4, "uno": 1, "dos": 2, "tres": 3, "cuatro": 4,
            "first": 1, "second": 2, "third": 3, "fourth": 4, "1st": 1, "2nd": 2, "3rd": 3, "4th": 4,
            "primer": 1, "primero": 1, "segundo": 2, "tercer": 3, "tercero": 3, "cuarto": 4, "1er": 1, "2do": 2, "3er": 3, "4to": 4}
_NUMBER = "|".join(sorted(_NUMBERS, key=len, reverse=True))
_PERIOD_WORD = r"(?:partial|parcial|periodo|period)"
#: "First Term" is in the owner's own template, where the exams are the cuts: used only when there are not enough of them.
_TERM_WORD = r"(?:term|trimestre|bimestre)"
#: Tabs that teach no period. Whole names only: "Introduction to the past" is content.
_NO_PERIOD = re.compile(
    r"(?:start here|welcome|getting started|introduction|home|general|course (?:guide|information)|about (?:the|this) course|"
    r"library|resources|help|announcements|for (?:professors|teachers)|"
    r"empieza aqui|comienza aqui|inicio|bienvenid[oa]s?|introduccion|presentacion|guia del curso|"
    r"informacion(?: general| del curso)?|acerca del curso|encuadre|biblioteca|recursos|ayuda|avisos|para (?:docentes|profesores))", re.I)


def _norm(label: str) -> str:
    """Fold accents and collapse whitespace so `Recuperación` matches `recuperacion`."""
    flat = unicodedata.normalize("NFKD", label or "")
    flat = "".join(c for c in flat if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", flat).strip()


@dataclass
class TabRule:
    """What happens to one tab. `reason` is shown in the UI so the guess is auditable."""

    section: int
    label: str
    kind: str = KIND_PERIOD
    period: Optional[int] = None
    slot: str = SLOT_CONTENT
    hidden: bool = False
    reason: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class TabMap:
    rules: List[TabRule] = field(default_factory=list)
    periods: int = 3
    needs_review: bool = False
    notes: List[str] = field(default_factory=list)

    def rule_for(self, section: int) -> Optional[TabRule]:
        for r in self.rules:
            if r.section == section:
                return r
        return None

    def to_dict(self) -> dict:
        return {"periods": self.periods, "needs_review": self.needs_review,
                "notes": list(self.notes), "rules": [r.to_dict() for r in self.rules]}

    @classmethod
    def from_dict(cls, data: dict) -> "TabMap":
        return cls(
            rules=[TabRule(**r) for r in data.get("rules", [])],
            periods=int(data.get("periods", 3)),
            needs_review=bool(data.get("needs_review", False)),
            notes=list(data.get("notes", [])),
        )


def classify(label: str) -> Optional[str]:
    """The special kind a tab name implies, or None for ordinary content/exam tabs."""
    flat = _norm(label)
    if _MAKEUP.search(flat):
        return KIND_MAKEUP
    if _ALWAYS_OPEN.search(flat):
        return KIND_ALWAYS_OPEN
    if _BANK.search(flat):
        return KIND_SKIP
    return None


def is_exam_tab(label: str) -> bool:
    """True for a tab that acts as a period boundary. Specials are never boundaries."""
    if classify(label) is not None:
        return False
    return bool(_EXAM.search(_norm(label)))


def _named(label: str, word: str) -> Optional[int]:
    """The period a tab names at its start ("Partial 2", "2do parcial · Family"), or None. "Exam, partial 2" is an exam."""
    flat = re.sub(r"^[^0-9A-Za-z]+", "", _norm(label)).lower()
    found = (re.match(rf"{word}\s*(?:no\.?\s*|#\s*)?({_NUMBER})\b", flat) or re.match(rf"({_NUMBER})\s+{word}\b", flat))
    return _NUMBERS[found.group(1)] if found else None


def _teaches_nothing(label: str) -> bool:
    return bool(_NO_PERIOD.fullmatch(re.sub(r"^[^0-9A-Za-z]+|[^0-9A-Za-z]+$", "", _norm(label))))


def _named_periods(ordered: Sequence[Dict], periods: int, *, cuts_work: bool) -> Optional[Dict[int, int]]:
    """{section: period} of the tabs that open a period by name, or None when the names don't settle it.

    They must be 1, 2, 3… in the order of the course. "Parcial 1" can also be the EXAM at the end of a period: then
    its content comes before it and none is left after the last one, and the cuts decide. A hidden "Partial 2" still
    counts, because many professors open each period when it starts.
    """
    for word in (_PERIOD_WORD, *(() if cuts_work else (_TERM_WORD,))):
        named = {t["section"]: n for t in ordered if (n := _named(t.get("label", ""), word))}
        numbers = list(named.values())
        if len(numbers) < 2 or numbers != list(range(1, len(numbers) + 1)) or len(numbers) > periods:
            continue
        plain = [t["section"] for t in ordered if t["section"] not in named and not t.get("hidden")
                 and classify(t.get("label", "")) is None and not _teaches_nothing(t.get("label", ""))]
        if any(section < min(named) for section in plain) and not any(section > max(named) for section in plain):
            continue
        return named
    return None


def _by_name(ordered: Sequence[Dict], named: Dict[int, int], periods: int) -> TabMap:
    """The map of a course whose tabs say their period. A welcome or a library is skipped, not "always open": that one
    would remove the dates its activities already have."""
    rules: List[TabRule] = []
    notes: List[str] = []
    current: Optional[int] = None
    before: List[str] = []
    for t in ordered:
        section, label = t["section"], t.get("label", "")
        current = named.get(section, current)
        special = classify(label)
        if t.get("hidden"):
            rules.append(TabRule(section, label, KIND_SKIP, hidden=True, reason="La pestaña ya está oculta en Moodle."))
        elif special is not None:
            rules.append(TabRule(section, label, special, reason=_SPECIAL_REASONS[special]))
        elif section not in named and (current is None or _teaches_nothing(label)):
            if not _teaches_nothing(label):
                before.append(label)
            rules.append(TabRule(section, label, KIND_SKIP, reason="No es de ningún parcial → no se toca."))
        else:
            exam = section not in named and is_exam_tab(label)
            rules.append(TabRule(section, label, KIND_PERIOD, period=current, slot=SLOT_EXAM if exam else SLOT_CONTENT,
                                 reason=("Pestaña de examen → última semana del parcial." if exam else f"Contenido del parcial {current}.")))
    if len(named) < periods:
        notes.append(f"Las pestañas nombran {len(named)} parciales y el curso tiene {periods}. Revisa el mapa a mano.")
    if before:
        notes.append(f"Antes del primer parcial hay pestañas sin parcial: {', '.join(before)}. Revisa el mapa a mano.")
    return TabMap(rules=rules, periods=periods, needs_review=bool(notes), notes=notes)


_SPECIAL_REASONS = {
    KIND_MAKEUP: "Nombre de examen de recuperación → va después del último parcial.",
    KIND_ALWAYS_OPEN: "Examen exploratorio/diagnóstico → siempre abierto, sin fechas.",
    KIND_SKIP: "Parece un banco de recursos → no se toca.",
}


def guess(tabs: Sequence[Dict], periods: int = 3) -> TabMap:
    """Pre-fill a tab map from the course's own tab strip.

    `tabs` is the probe's output: dicts with `section`, `label` and (optionally) `hidden`,
    **in course order** — the order is the data, not the names.
    """
    ordered = sorted(tabs, key=lambda t: t["section"])
    exam_sections = [t["section"] for t in ordered
                     if not t.get("hidden") and is_exam_tab(t.get("label", ""))]
    named = _named_periods(ordered, periods, cuts_work=len(exam_sections) >= periods - 1)
    if named:
        return _by_name(ordered, named, periods)

    notes: List[str] = []
    needs_review = False
    # Only the first `periods - 1` exams are boundaries; the last exam closes the last period.
    cuts = set(exam_sections[:periods - 1])
    if len(exam_sections) < periods - 1:
        needs_review = True
        notes.append(
            f"Sólo se reconocieron {len(exam_sections)} pestaña(s) de examen y hacen falta "
            f"{periods - 1} para dividir en {periods} parciales. Revisa el mapa a mano."
        )

    rules: List[TabRule] = []
    current = 1
    for t in ordered:
        section, label = t["section"], t.get("label", "")
        hidden = bool(t.get("hidden"))

        if hidden:
            rules.append(TabRule(section, label, KIND_SKIP, hidden=True,
                                 reason="La pestaña ya está oculta en Moodle."))
            continue

        special = classify(label)
        if special is not None:
            rules.append(TabRule(section, label, special, hidden=hidden, reason=_SPECIAL_REASONS[special]))
            continue

        exam = section in exam_sections
        rules.append(TabRule(
            section, label, KIND_PERIOD,
            period=min(current, periods),
            slot=SLOT_EXAM if exam else SLOT_CONTENT,
            hidden=hidden,
            reason=("Pestaña de examen → última semana del parcial." if exam
                    else f"Contenido del parcial {min(current, periods)}."),
        ))
        if section in cuts:
            current += 1

    return TabMap(rules=rules, periods=periods, needs_review=needs_review, notes=notes)
