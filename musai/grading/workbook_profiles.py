"""Supported workbook grading profiles and UI-safe defaults.

This registry is the seam the future settings screen will read.  A profile is selectable only
after it has a clean reference, structured evidence schema, deterministic scorer and tests.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class WorkbookProfile:
    key: str
    subject: str
    label: str
    reference_path: Path
    assignment_markers: tuple[str, ...]
    prompt_version: str = "evidence-v1"
    rubric_version: str = "flexible-identity-v1"

    def option(self) -> dict:
        """Non-sensitive shape suitable for a CLI or future UI selector."""
        return {
            "value": self.key,
            "label": self.label,
            "subject": self.subject,
            "prompt_version": self.prompt_version,
            "rubric_version": self.rubric_version,
        }


PROFILES = (
    WorkbookProfile(
        key="sparkling_1_page_12_v1",
        subject="INGLES I",
        label="Sparkling 1 · page 12",
        reference_path=Path("resources/sparkling_1_p_12.jpeg"),
        assignment_markers=(
            "sparkling 1", "page 12", "vocabulary booster", "academic words",
            "reading comprehension", "graded out of 100",
        ),
    ),
    WorkbookProfile(
        key="sparkling_2_page_10_v1",
        subject="INGLES II",
        label="Sparkling 2 · page 10",
        reference_path=Path("resources/sparkling_2_p_10.jpeg"),
        assignment_markers=(
            "sparkling 2", "page 10", "lead-in discussion", "agree or disagree",
            "four apps", "graded out of 100",
        ),
    ),
    WorkbookProfile(
        key="sparkling_3_pages_60_61_v1",
        subject="INGLES III",
        label="Sparkling 3 · pages 60–61",
        reference_path=Path("resources/sparkling_3_p_60&61.jpeg"),
        assignment_markers=(
            "sparkling 3", "pages 60 and 61", "past participles",
            "present perfect table", "since or for", "graded out of 100",
        ),
    ),
)

BY_KEY = {profile.key: profile for profile in PROFILES}
BY_SUBJECT = {profile.subject: profile for profile in PROFILES}


def for_subject(subject: str) -> WorkbookProfile | None:
    return BY_SUBJECT.get(str(subject or "").strip().upper())


def options() -> list[dict]:
    return [profile.option() for profile in PROFILES]
