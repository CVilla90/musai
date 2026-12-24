"""The README's promise, enforced across the whole engine rather than one corner of it.

`README.md` says, of this repository:

    > Student records, operational notes, and live course data stay private.

and the source keeps that promise by convention: real colleagues appear as **Colleague A / B /
C**, never by name (`backup.py`, `restore.py`, `hub.py`, `discover.py` all do this).

🔴 **The only test enforcing it looked at the help corpus.** `test_help_docs.py` has
`test_no_topic_names_a_person`, which walks `CORPUS` — the Markdown topics — and nothing else.
So on 2026-08-22 a batch of new writers and comments went in naming a real colleague six times
across five files, and the full suite stayed green. The property was real, the convention was
followed everywhere it had been noticed, and **the guard was scoped to the file where someone
had once been burned** rather than to the property.

⭐ *Scope the system, not the file.* A rail that depends on the next author remembering the
convention is not a rail.

⚠️ This deliberately checks SOURCE, not the working notes. `ENFERMERIA_PILOT.md`,
`HANDOFF.md`, `RUNBOOK.md` and `scratchpad/` name real people on purpose — they are the private
operational record and are gitignored. This test guards what actually ships.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

#: 🔴 The names and usernames to forbid live in an ignored file, never in the repository: a
#: list of real people's names in a public test is the very leak it guards against (the
#: December 8, 2026 publication review). One term per line. Where the file is absent (a fresh
#: clone, CI), the identity checks skip visibly instead of passing silently.
DENYLIST = ROOT / "private" / "source-identity-denylist.txt"

#: Where the promise applies: everything that ships.
SHIPPED = (("musai", (".py", ".html", ".md")), ("tests", (".py",)), ("docs/help", (".md",)), (".agents", (".md",)))

#: The two deliberate public lines, both in `chrome.html`: the founder's name on the About page and in the footer,
#: and the address the terms give, which the founder chose to publish.
_PUBLIC_CREDIT = re.compile(r'\{% set founder_(?:name|email) = "[^"]*" %\}')


def identity_pattern(terms):
    identities = sorted({term.strip() for term in terms if term.strip()}, key=len, reverse=True)
    if not identities:
        return re.compile(r"(?!)")
    return re.compile(r"(?<![\w@])(?:" + "|".join(map(re.escape, identities)) + r")(?![\w@])")


def denylist_pattern():
    if not DENYLIST.is_file():
        pytest.skip("private/source-identity-denylist.txt is not on this machine")
    return identity_pattern(DENYLIST.read_text(encoding="utf-8").splitlines())


def _shipped_files():
    yield ROOT / "README.md"
    for directory, suffixes in SHIPPED:
        for path in sorted((ROOT / directory).rglob("*")):
            if path.suffix in suffixes and "__pycache__" not in path.parts:
                yield path


def test_no_shipped_file_names_a_real_person_or_account():
    """Names, Moodle usernames and private addresses from the local denylist. A username is half
    a credential here: `credentials.resolve` reads `MOODLE_PWD_<USERNAME>` out of `.env`."""
    pattern = denylist_pattern()
    hits = []
    for path in _shipped_files():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            found = pattern.search(_PUBLIC_CREDIT.sub("", line))
            if found:
                hits.append(f"{path.relative_to(ROOT).as_posix()}:{number} — use Colleague A/B/C or a placeholder")
    assert not hits, "\n".join(hits)


def test_the_pattern_catches_exact_names_and_addresses():
    """The positive control: a guard is only worth having if it fires on what it looks for."""
    pattern = identity_pattern(["Example Person", "example.owner@example.net", "xuser"])
    assert pattern.search("# measured on Example Person's course")
    assert pattern.search("mail example.owner@example.net.")
    assert pattern.search("MOODLE_PWD for xuser")
    assert not pattern.search("Example Personality")
    assert not pattern.search("xexample.owner@example.net")


def test_the_anonymisation_convention_is_actually_in_use():
    """A guard that passes because nobody writes comments any more is not a guard."""
    hits = [p.relative_to(ROOT).as_posix() for p in _shipped_files()
            if re.search(r"\bColleague [ABC]\b", p.read_text(encoding="utf-8"))]
    assert len(hits) >= 3, f"the Colleague A/B/C convention has all but vanished: {hits}"


def test_the_readme_still_makes_the_promise_this_enforces():
    """If someone deletes the promise, this file becomes a rule nobody agreed to."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "Student records, operational notes, and live course data stay private" in readme
