"""One repeatable recovery trial. Learners, Moodle state and grading stay in memory."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

from musai.coursedates.recovery import plan as plan_reopening
from musai.grading.engine import ActivityResult, compute_partial, pct_to_10
from musai.grading.recovery import score

PILOT_GROUP = "FCCF_Eng_I"
PILOT_MOODLE_ID = "162"
JOB_KIND = "recovery_simulation"
ZONE = ZoneInfo("America/Chihuahua")
ORIGINAL_DUE = datetime(2027, 2, 21, 23, 59, tzinfo=ZONE)
COURSE_END = datetime(2027, 5, 28, 23, 59, tzinfo=ZONE)
RECOVERY_RATE = 0.70
QUIZ, HOMEWORK = "fixture-quiz", "fixture-homework"


@dataclass(frozen=True)
class Learner:
    identifier: str
    name: str
    joined_at: datetime
    dropped_at: datetime | None = None


@dataclass(frozen=True)
class Submission:
    attempt_id: str
    body: str
    submitted_at: datetime
    fixture_score: float
    warning: bool = False

    def version(self, rubric_version: str) -> tuple[str, str]:
        return sha256(self.body.encode()).hexdigest(), rubric_version


class Simulation:
    """A virtual clock and a small gradebook with no live adapters or credentials."""

    def __init__(self):
        self.now = ORIGINAL_DUE - timedelta(days=21)
        self.names = {QUIZ: "English greetings quiz", HOMEWORK: "Writing a short introduction"}
        self.roster: dict[str, Learner] = {}
        self.originals: dict[tuple[str, str], float | None] = {}
        self.submissions: dict[tuple[str, str], Submission] = {}
        self.raw_grades: dict[tuple[str, str], dict] = {}
        self.events: list[dict] = []
        self.opened_at: datetime | None = None
        self.rubric = "introduction-v1"
        self.moodle_dates = {QUIZ: {"timeclose": ORIGINAL_DUE.isoformat()},
                             HOMEWORK: {"duedate": ORIGINAL_DUE.isoformat(), "cutoffdate": ORIGINAL_DUE.isoformat()}}
        self.date_writes = 0

    def log(self, event, phase, outcome, **data):
        self.events.append({"event": event, "phase": phase, "outcome": outcome,
                            "simulated_at": self.now.isoformat(), **data})

    def enrolled_for_partial(self) -> list[str]:
        return [uid for uid, learner in self.roster.items() if learner.joined_at <= ORIGINAL_DUE
                and (learner.dropped_at is None or learner.dropped_at > self.now)]

    def join(self, identifier, name, *, log=True):
        if identifier in self.roster:
            raise ValueError("Learner already exists in the simulation.")
        self.roster[identifier] = Learner(identifier, name, self.now)
        if log:
            late = self.now > ORIGINAL_DUE
            self.log("late_enrollment" if late else "learner_joined", "roster", "warning" if late else "done",
                     learner_id=identifier)
        self.check_reopening()

    def drop(self, identifier):
        self.roster[identifier] = replace(self.roster[identifier], dropped_at=self.now)
        self.log("learner_dropped", "roster", "done", learner_id=identifier)
        self.check_reopening()

    def finalize_original(self, learner_id, activity_id, raw_pct):
        key = (learner_id, activity_id)
        if (learner_id not in self.enrolled_for_partial() or activity_id not in self.names
                or key in self.originals or self.opened_at):
            raise ValueError("This original grade is outside the open grading scope.")
        # None is an explicitly resolved missing submission. An absent key stays pending.
        self.originals[key] = raw_pct
        self.check_reopening()

    def pending(self):
        return [uid for uid in self.enrolled_for_partial()
                if any((uid, activity_id) not in self.originals for activity_id in self.names)]

    def check_reopening(self):
        if self.opened_at or not ORIGINAL_DUE < self.now < COURSE_END or not self.enrolled_for_partial() or self.pending():
            return False
        change = plan_reopening({"moodle_course_id": "simulation", "activities": [
            {"cmid": key, "modname": kind, "name": self.names[key], "section": 1, "tab": "Partial 1",
             "original_due": ORIGINAL_DUE.isoformat(), "recovery_close": COURSE_END.isoformat(),
             "controls": {"visible": "1"}}
            for key, kind in ((QUIZ, "quiz"), (HOMEWORK, "assign"))
        ]})
        for activity in change.writable:
            for field in activity.changes:
                self.moodle_dates[activity.cmid][field.field] = field.when.replace(tzinfo=ZONE).isoformat()
                self.date_writes += 1
        self.opened_at = self.now
        self.log("recovery_opened", "recovery", "done", activities=len(change.writable),
                 closes_at=COURSE_END.isoformat(), recovery_percent=round(RECOVERY_RATE * 100))
        return True

    def submit(self, learner_id, activity_id, attempt_id, body, raw_pct, *, warning=False):
        if (not self.opened_at or not self.opened_at <= self.now <= COURSE_END
                or learner_id not in self.enrolled_for_partial() or activity_id not in self.names):
            raise ValueError("This submission is outside the simulated recovery window.")
        self.submissions[(learner_id, activity_id)] = Submission(attempt_id, body, self.now, raw_pct, warning)

    def regrade(self, learner_id=None):
        if not self.opened_at or (learner_id is not None and learner_id not in self.enrolled_for_partial()):
            raise ValueError("This regrade is outside the simulated recovery scope.")
        counts = {"evaluated": 0, "reused": 0, "protected": 0, "flags": 0}
        for (uid, activity), submission in self.submissions.items():
            if uid not in self.enrolled_for_partial() or (learner_id is not None and uid != learner_id):
                continue
            key = uid, activity
            if self.originals[key] is not None:
                counts["protected"] += 1
                continue
            version = submission.version(self.rubric)
            saved = self.raw_grades.get(key)
            reuse = saved and saved["version"] == version
            if reuse:
                counts["reused"] += 1
                raw_pct = saved["raw_pct"]
            else:
                counts["evaluated"] += 1
                raw_pct = submission.fixture_score
            result = score(raw_pct=raw_pct, submitted_at=submission.submitted_at.isoformat(),
                           original_due=ORIGINAL_DUE.isoformat(), closes_at=COURSE_END.isoformat(),
                           opens_at=self.opened_at.isoformat(), baseline_pct=self.originals[key],
                           multiplier=RECOVERY_RATE)
            self.raw_grades[key] = {**result, "version": version, "attempt_id": submission.attempt_id}
            if submission.warning and not reuse:
                counts["flags"] += 1
                self.log("submission_flagged", "grading", "warning", learner_id=uid, activity_id=activity)
        self.log("regrade_completed", "grading", "done", scope="learner" if learner_id else "group",
                 **counts, gemini_tokens=0)
        return counts

    def partial_grade(self, learner_id, *, recovery=False):
        grades = []
        for index, (activity_id, name) in enumerate(self.names.items(), start=1):
            key = learner_id, activity_id
            saved = self.raw_grades.get(key) if recovery else None
            value = saved["effective_pct"] if saved else self.originals.get(key)
            grades.append(ActivityResult(index, "general", name, value))
        total, _ = compute_partial(grades, weight_general=1, weight_special=0, weight_exam=0)
        return pct_to_10(total)


def run():
    """Exercise the full partial with fake data and return a queryable job receipt."""
    sim = Simulation()
    for uid, name in (("01", "Learner 01"), ("02", "Learner 02"), ("03", "Learner 03")):
        sim.join(uid, name, log=False)
    sim.log("simulation_started", "setup", "done", learners=3, activities=len(sim.names))
    sim.now = ORIGINAL_DUE - timedelta(days=7)
    sim.join("04", "Learner 04")
    sim.now = ORIGINAL_DUE + timedelta(hours=2)
    sim.join("05", "Learner 05")
    for uid, activity, raw in (("01", QUIZ, 84), ("01", HOMEWORK, 92), ("02", QUIZ, 80),
                               ("03", QUIZ, 65), ("04", QUIZ, 90), ("04", HOMEWORK, None)):
        sim.finalize_original(uid, activity, raw)
    before = sim.pending()
    sim.log("grading_pending", "recovery", "waiting", pending=len(before))
    sim.drop("03")
    after_drop = sim.pending()
    sim.log("grading_pending", "recovery", "waiting", pending=len(after_drop))
    sim.now += timedelta(minutes=1)
    sim.finalize_original("02", HOMEWORK, None)
    sim.check_reopening()

    sim.now += timedelta(days=2)
    sim.submit("02", HOMEWORK, "draft-02", "Hello, I am a first-semester student.", 90, warning=True)
    sim.submit("04", HOMEWORK, "draft-04", "Hi! I enjoy reading and studying English.", 80)
    sim.submit("01", QUIZ, "quiz-01-second", "Simulated second attempt", 100)
    single = sim.regrade("02")
    recovered = sim.raw_grades[("02", HOMEWORK)]
    group = sim.regrade()
    sim.now += timedelta(days=1)
    sim.submit("02", HOMEWORK, "draft-02-revised", "Hello, I am an English student. I like reading.", 95)
    changed = sim.regrade()
    sim.now = COURSE_END + timedelta(minutes=1)
    sim.log("course_ended", "recovery", "done")
    repeat = sim.regrade()

    rows = []
    for uid, learner in sim.roster.items():
        disposition = ("dropped" if learner.dropped_at else "late" if learner.joined_at > ORIGINAL_DUE
                       else "in_scope")
        rows.append({"id": uid, "name": learner.name, "disposition": disposition,
                     "original_items": sum(key[0] == uid for key in sim.originals),
                     "original": sim.partial_grade(uid) if disposition == "in_scope" else None,
                     "recovery": sim.partial_grade(uid, recovery=True) if disposition == "in_scope" else None})

    valid = (before == ["02", "03"] and after_drop == ["02"] and sim.opened_at is not None
             and sim.date_writes == 2 and sim.moodle_dates[HOMEWORK]["duedate"] == ORIGINAL_DUE.isoformat()
             and sim.moodle_dates[HOMEWORK]["cutoffdate"] == sim.moodle_dates[QUIZ]["timeclose"] == COURSE_END.isoformat()
             and recovered["effective_pct"] == 63 and single["evaluated"] == single["flags"] == 1
             and group["evaluated"] == group["reused"] == group["protected"] == 1
             and changed["evaluated"] == changed["reused"] == 1 and sim.raw_grades[("02", HOMEWORK)]["effective_pct"] == 66.5
             and repeat["evaluated"] == 0 and repeat["reused"] == 2
             and sim.originals[("03", QUIZ)] == 65 and sim.partial_grade("01", recovery=True) == sim.partial_grade("01"))
    if not valid:
        raise RuntimeError("The recovery simulation did not meet its expected outcomes.")
    return {"ok": True, "simulation": True, "original_due": ORIGINAL_DUE.isoformat(),
            "course_end": COURSE_END.isoformat(), "opened_at": sim.opened_at.isoformat(),
            "recovery_percent": round(100 * RECOVERY_RATE), "roster": rows,
            "deadlines": sim.moodle_dates, "date_writes": sim.date_writes,
            "example_score": {key: recovered[key] for key in ("raw_pct", "effective_pct")},
            "regrades": {"single": single, "group": group, "changed": changed, "repeat": repeat},
            "gemini_tokens": 0, "events": sim.events}
