"""What works best in a course: MUS+AI's defaults, for any subject. A professor who asks for something else gets it.

They come from auditing real courses on a phone and on a computer (the owner, December 25, 2026). The words are Gemini's
part (`RULES`); the rest is decided here, in code, so it costs nothing and is always the same.
"""

import re

#: Letters that fit in an activity's name on a phone without breaking it into several lines.
LONGEST_NAME = 36

#: Added to every prompt that writes content.
RULES = f"""Good practice, unless the professor asks for something else:
- Names: when you choose the name of an activity, use at most {LONGEST_NAME} characters, so it fits on a phone. A name the
  professor gives stays exactly as they wrote it.
- Tone: speak to students with confidence. Do not plead with them or sell them a task so that they do it, as in "it's super
  easy, please do it!". Saying that something is easy or how long it takes is fine when it helps them.
- Criteria: each one names one thing that can be seen in the work, in the language of the content.
- A shortanswer question lists every correct way to write its answer, such as "do not" and "don't", or "0.5" and "1/2".
- Never send students to something they cannot open yet."""

#: When students see the right answers of a quiz.
ANSWERS = ("now", "closed", "never")
#: Moodle's review options that give an answer away, in the moments of its form.
_TELLS = ("rightanswer", "specificfeedback", "generalfeedback")
_MOMENTS = ("immediately", "open", "closed")

EXAM_LIMITS = ("An exam works best with a closing date, a time limit and a number of attempts. Tell me the ones you want "
               "and I'll add them.")
ANSWERS_NEED_A_DATE = ("The right answers will show when the quiz closes, and it has no closing date yet. Tell me the date "
                       "and I'll add it.")

_EXAM = re.compile(r"\b(?:ex[aá]m(?:en|enes|s)?|midterms?|parcial|departamental|extraordinario)\b", re.I)
_REHEARSAL = re.compile(r"pr[aá]ctic|repaso|review|gu[ií]a|guide|mock|simulacro|diagn[oó]stic", re.I)
_SPANISH = frozenset("el la los las de del que y en un una unos unas para con por se su sus tu tus al es son como más".split())
_ENGLISH = frozenset("the of and to in a an for with your you on is are be by as at this that from or their its".split())


def is_exam(name: str) -> bool:
    """An exam by its name, and not the practice for one."""
    return bool(_EXAM.search(name or "")) and not _REHEARSAL.search(name or "")


def settle(action) -> None:
    """A new quiz with a limited number of attempts and a closing date keeps its answers until it closes: with a second
    attempt, or a classmate who has not taken it, they would give it away."""
    if action.kind == "quiz" and action.show_answers is None and action.attempts and action.closes:
        action.show_answers = "closed"


def notes(actions) -> list[str]:
    """What the professor may want to add to a new quiz."""
    found = []
    for action in actions:
        if action.kind != "quiz":
            continue
        if is_exam(action.name) and not (action.closes and action.limit_minutes and action.attempts):
            found.append(EXAM_LIMITS)
        elif action.show_answers == "closed" and not action.closes:
            found.append(ANSWERS_NEED_A_DATE)
    return list(dict.fromkeys(found))


def answer_fields(show: str | None, offered) -> dict[str, str]:
    """Moodle's checkboxes for `show`, among the ones its form offers."""
    if show is None:
        return {}
    moments = {"now": _MOMENTS, "closed": ("closed",), "never": ()}[show]
    return {field + moment: str(int(moment in moments)) for field in _TELLS for moment in _MOMENTS
            if field + moment in offered}


def typed_answers(choices: list[str]) -> list[str]:
    """The accepted answers of a typed question. A phone writes ’ where a computer writes ', and Moodle compares letter by
    letter: both are right."""
    both = [variant for choice in choices for variant in (choice, choice.replace("’", "'"), choice.replace("'", "’"))]
    return list(dict.fromkeys(both))


def in_spanish(text: str) -> bool:
    """The language of a description, for the few words MUS+AI adds to it."""
    words = re.findall(r"[a-záéíóúñü]+", (text or "").casefold())
    return sum(word in _SPANISH for word in words) > sum(word in _ENGLISH for word in words)


def language(text: str) -> str | None:
    """"es" or "en" only when the text is plainly in that one language; None when it is short or mixes both."""
    words = re.findall(r"[a-záéíóúñü]+", (text or "").casefold())
    spanish = sum(word in _SPANISH for word in words)
    english = sum(word in _ENGLISH and word != "a" for word in words)  # "a" is a Spanish word too, and "a)" a list
    return "es" if spanish > 1 and not english else "en" if english > 1 and not spanish else None
