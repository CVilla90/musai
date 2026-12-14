"""Official SEGA evaluation labels shared by grading and special exams."""

import unicodedata

EXTRAORDINARIO = "EXTRAORDINARIO"
SUFICIENCIA = "TITULO SUFICIENCIA"
SPECIAL_PERIODS = (EXTRAORDINARIO, SUFICIENCIA)
PERIODS = ("PARCIAL 1", "PARCIAL 2", "EXAMEN FINAL ORDINARIO", *SPECIAL_PERIODS)


def normalized(value: str) -> str:
    return " ".join("".join(ch for ch in unicodedata.normalize("NFKD", value.upper())
                            if not unicodedata.combining(ch)).split())


def evaluation_label(value: str) -> str:
    text = normalized(value)
    return SUFICIENCIA if text == "TITULO DE SUFICIENCIA" else text


def is_special_period(value: str) -> bool:
    return evaluation_label(value) in SPECIAL_PERIODS
