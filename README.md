# MUSAI

A professor's cockpit for Moodle: read a course, map its activities to grading partials,
compute partial grades, prepare activity-grade drafts from photographed work, write due dates
back, publish course content, and message a roster — each of them a slow, error-prone job that a
university teacher otherwise does by hand, several times a semester, across several groups.

MUSAI drives Moodle the way a person does — through the browser, with Playwright — because the
target install exposes no usable web service API. That single constraint shapes everything
here: every write is a form submission that can silently do nothing, so the interesting part of
this codebase is not the automation, it is the **verification and the refusals**.

> This repository contains the reusable application and the founder's public profile.
> Student records, operational notes, and live course data stay private.

---

## Why it is built the way it is

Three properties drove most of the design, and they are worth stating up front because they
explain choices that otherwise look paranoid.

**A write can succeed and report nothing, or fail and report success.** Moodle's forms accept a
POST, redirect, and render a page that looks identical whether or not the field changed. So the
authoritative reading of any value is that activity's own edit form, re-fetched afterwards —
never the page you just submitted, and never the step message the writer emitted. Several
writers in this repo shipped in a state where their own post-check was the only thing reporting
that they had done nothing at all.

**A remote system's error message is a hypothesis, not a diagnosis.** A click that times out
after 30 seconds while the server is still working produces an exception naming the server. Act
on that and you retry an operation that already succeeded. Timeouts here resolve to
*unknown* — `ok=None`, never `ok=False` — because *failed* invites a retry and *unknown*
invites a verification, and only one of those is safe when the operation reaches students.

**The moment a second user exists, every unscoped query is a data leak.** Ownership is not a
filter applied at the call site; it is the only way a route may reach a course
(`web/deps.py`), and a NULL owner belongs to *nobody* rather than to everybody — the
helpful-looking `owner == me OR owner IS NULL` is the version that leaks. A test walks
`app.routes`, finds every path containing `{course_id}`, and asserts each one 404s for a
non-owner, so a route added next month is covered the day it is written.

## The three rails

Messaging now uses Moodle's authenticated internal AJAX service for live sends, with an
explicit roster and one message id per confirmed recipient. Sequential campaigns reuse an
in-memory browser session; form previews remain isolated. Atomic local records block duplicate
and uncertain dispatches. Run `python -m musai.messaging.cli --campaign <file>` for a dry run;
add `--apply` only for an approved announcement. Production tests must use `--only-me`.

For an approved multi-group campaign on the upgraded `virtual3` host, the November 19
workflow in the local `scratchpad/reminder_20261119.py` is a reference for using one
authenticated HTTP session. It checks every roster before dispatch using Moodle's current
student role and active enrollment status, reconciles the roster against MUSAI, and excludes
suspended students. The participant page uses `M.cfg.userId` and `M.cfg.courseId`; a link
with `page=0` can toggle page size. Each group needs one AJAX dispatch and one correlated
positive message ID per recipient. Use those receipts for the audit and reconcile any
ambiguous result before sending again. Prepare a fresh campaign for new announcements.

1. **Save, never confirm.** The grade-upload adapter is structurally incapable of clicking the
   irreversible control. A human confirms grades.
2. **Explicit writes.** Publish, apply, grade, and send actions in the professor cockpit act
   on the selected course after the workflow's required reviews and confirmations.
3. **The student-facing assistant is read-only**, in its own process, as a restricted database
   role. It can never reach grading or upload code.

## SEGA grade save

The live save path is separate from the read-only diff adapter. It requires an exact operation
token naming the group and evaluación, a complete current-semester matrícula match, a successful
live dry-run for every local grade, and an evaluation date stored as `DD/MM/YYYY`. Existing
conflicting grades, `NP`, disabled controls, missing students, extra students or unavailable grade
options refuse the operation before the save control is reached.

SEGA renders two same-name grade selects in each Angular row: one visible numeric control and one
hidden categorical fallback. The writer addresses the row by matrícula at selection time and uses
only the visible control that carries numeric options. Once all staged values exactly match the
MUSAI plan, it targets the one exact *Guardar Cambios de &lt;evaluación&gt;* button and waits for the
grade-save POST response. It never searches for an arbitrary submit control. Verification happens
in a separate browser context and login; only a complete fresh match marks the local rows `saved`.
A timeout or incomplete read remains `unknown` and is never retried automatically.

The first live save on 2026-09-14 exposed and documented two useful refusal cases before any write:
the duplicate hidden select and SEGA's mandatory evaluation date. After binding the date to the
matching Moodle activity cutoff, one save wrote and a separate login verified 30/30 grades. A
second read-only diff reported 30 matches and no blank, missing, unreadable or extra rows.

On 2026-10-19, a seven-group Parcial 2 batch saved and independently verified all 196 grades
using the authorized evaluation date. Every group passed its initial live diff, one save and
fresh verification, then an additional read-only comparison. The batch took about 14 minutes,
made no grading-model requests, and preserved existing activity grades and recovery records.
Private atomic checkpoints, per-group logs and stage timings support compact progress reporting
and reconciliation without automatically repeating uncertain saves.

The reusable `python -m musai.automation.sega_batch` runner now defaults to dry-run, reuses one
authenticated upload session across a same-owner batch, and produces the verification and final
diff from each group's separately authenticated fresh snapshot. Explicit per-group save tokens
and `--apply` remain required. Atomic manifests skip unchanged completed work and refuse to
resume uncertain saves automatically; compact console events keep detailed logs in a private
file. These improvements are covered by offline tests and have not been benchmarked live.
All per-student selection and verification checks remain in place.

## Activity grader

For Moodle video forums, use the [audiovisual grading guide](docs/help/grade-audiovisual-forums.md)
or invoke `$musai-audiovisual-grading` from the MUSAI repository. The workflow covers screening,
scoring, forum feedback, and verification in MUSAI's Grades matrix.

### Partial recovery windows

Recovery preserves the first-window activity grades, partial grades and original deadlines
before reopening access. Late work is scored with the original rubric and multiplied by 0.80;
on-time grades and partial weights remain unchanged. Recovery closes with the live Exam 2
deadline. Assignments retain their original due date and extend only the cutoff; quizzes
extend only their close date. Moodle's assignment minute selector may require a 23:55 cutoff.

**Grades → Recovery window** shows recorded grades separately from manually prepared recovery
proposals. There is no date-triggered grading or upload. Ordinary gradebook imports preserve
the recovery baseline instead of importing unpenalized raw scores over it, and the normal
calendar workflow leaves recovery activities alone.

The reusable local runner is `python -m musai.grading.recovery_cli --group GROUP --inspect`,
then `--open` for a dry run, and `--open --apply` for an explicitly authorized date change.
`--preview evidence.json` prepares a separate proposal from reviewed timestamped raw-score
evidence. `musai.grading.recovery.draft_workbook` reuses the cached Gemini 3.5 Flash-Lite
pipeline; eligibility and all arithmetic remain deterministic. Automatic quiz-evidence
extraction and replacement of conflicting saved SEGA grades are separate follow-up workflows.
Opening recovery never invokes either grading or SEGA.

**Feasibility: yes.** Moodle's lack of an API is inconvenient, but it is not a blocker. A
read-only inspection of a live Moodle 3.3 assignment on 2026-09-01 confirmed the complete path:

- the grading table exposes a stable submission state, submission time, file links, grade input
  and feedback textarea for each student;
- Quick grading and an **All** page-size option are present, so one fresh page can contain the
  complete roster;
- the assignment description can carry both the instructions and the point rubric; and
- the table has one bulk-save form that can be re-opened afterwards to verify every value.

The inspected activity had both the easy deterministic case (no submission) and a photographed
JPEG submission. No student file was opened or sent to an AI during the feasibility check.

**Current status (2026-09-14): inventory, deterministic missing-work grades, bounded workbook
vision, and verified one-row and batch writes are implemented and live-verified.** The course
reader retains an assignment's stable Moodle activity id and module type; the cockpit has an
Activity grader tab; the professor can save, edit or remove an optional guide; and a background
job reads the instructions, deadline and every quick-grading row before any private file is
downloaded.

The submitted-work pilot covered a fresh 30-student roster: 18 submissions (17 images and one
PDF) and 12 missing submissions. Gemini 3.5 Flash-Lite performed only structured visual
transcription — page identity, name/date evidence and visible answers. Deterministic code applied
the fixed answer key, validity gates and 25/25/30/10/10 rubric, then produced a very short feedback
comment. After review, the batch writer re-read every row, re-downloaded every artifact, matched
every content hash, filled all 18 grade/comment pairs, submitted Moodle's one quick-grading form
once, and verified 18/18 grades and comments from a fresh read. A new gradebook export then drove
the exact 60/20/20 partial calculation for all 30 current students. Private artifact copies were
kept only through verification.

The owned-course gate, encrypted Moodle credentials, paid no-train Gemini key, bounded AI calls,
structured outputs, cost metering, and `needs_review` result are all part of that path. What remains
is exposing the submitted-work pipeline as the complete persistent review/approval queue in the
cockpit; today that batch orchestration is an operational pipeline around the reusable engine.

### The smallest useful interface

This is **an activity-first review queue**, not another whole-course spreadsheet and not a chat
agent. The experimental grade matrix is parked; it remains available, but the grader does not
depend on it.

```text
Workbook Activity: Parcial 1                              Open in Moodle ↗
33 students   32 no submission   1 ready   0 need attention

Grading guide
[ Moodle instructions and rubric, imported as the starting point          ]
[ Optional instructor override: what should MUSAI do differently?         ]
Late work: [Ignore lateness ▾]                         [Save guide]

[Refresh submissions]                              [Draft submitted work]

┌ No submission · 32 students ────────────────────────────────────┐
│ Moodle says no file was submitted → proposed grade 0             │
│                                        [Review names] [Approve batch] │
└─────────────────────────────────────────────────────────────────────┘

┌ Submitted · Student name · on time ───────────────────────────────────┐
│ [photo, zoomable]       Vocabulary                 22 / 25        │
│                         Academic words             25 / 25        │
│                         Reading                     24 / 30        │
│                         Name and date               10 / 10        │
│                         Readable photo              10 / 10        │
│                         Proposed                    91 / 100       │
│                         [Needs attention] [Edit] [Approve & next] │
└────────────────────────────────────────────────────────────────────────┘

                                      [Save approved drafts to Moodle]
```

The normal path is short: open an activity, check or adjust its guide, refresh, draft, review the
submitted work with **Approve & next**, then save the approved set. The large no-submission group
is reviewed as one explicit batch instead of forcing 32 ceremonial clicks. Filters show only
**Ready**, **Needs attention**, **Approved**, or **Saved** when the queue is large.

The assignment description is the base specification. MUSAI copies its instructions and rubric
into the grading context automatically; the professor's saved guide is a short, authoritative
override, not a second assignment description to maintain. For the first version it lives in the
existing `Activity.rubric` field: save and edit replace the current guide, while remove returns to
the Moodle-only default. Every grade draft stores a snapshot of the exact description and guide
it used, so editing tomorrow's guide cannot rewrite yesterday's evidence.

### What is deterministic, and what needs vision

Code handles facts; the model handles judgment.

| Decision | Owner |
|---|---|
| Moodle says **no submission** → propose `0` | deterministic rule |
| submitted before/after the due or grace date | deterministic timestamp comparison |
| existing Moodle grade, changed file, duplicate student, unsupported file | refuse or flag |
| page number, name and handwritten date are visible | vision, with evidence |
| answers satisfy each rubric item | vision, with a score and short rationale |
| image is cropped, unreadable or ambiguous | vision flags it; human decides |
| final grade and feedback sent to Moodle | professor approval only |

Lateness is a small structured control rather than prose interpreted by the model: ignore it,
flag work after Moodle's deadline, or accept without penalty until a chosen grace date. The model
is shown the result; it never performs calendar policy or penalty arithmetic.

One bounded Gemini request receives the assignment description, saved guide, expected student's
name, submission timestamp and all submitted pages. It must return structured rubric rows:
`criterion`, `points_awarded`, `points_possible`, `evidence`, and `uncertain`, plus a proposed
total, short student-facing feedback, and `needs_human_review`. The artifact and assignment HTML
are untrusted data, never model instructions. A submission cannot call tools or alter its rubric.

There is no magic confidence percentage. A blurry name is **uncertain**, a cropped page is
**uncertain**, and contradictory evidence is **uncertain**. Those drafts enter **Needs attention**
and cannot be approved in bulk.

### The write rail

AI output never goes directly to Moodle. Before a live save, the writer re-opens a fresh grading
page, selects **All**, and matches each approved draft by Moodle's stable per-student field id plus
the row identity. It refuses if the roster, file, existing grade, maximum points, or assignment
identity changed since the read. It fills only approved grade/comment pairs and submits Moodle's
quick-grading save control once.

Then it opens another fresh page and compares every intended grade and comment with what Moodle
now renders. The result for each row is `saved`, `refused`, or `unknown`; a timeout is never
reported as failure and never invites an automatic retry. Existing grades are skipped by default.
Regrading one requires an explicit per-student action.

### Build slices and acceptance

1. **Inventory (read-only) — implemented and live-verified.** Add the Moodle activity id to `Activity`; import
   the description, max grade, due date, complete roster, statuses, timestamps and file metadata.
   Do not download files yet. Accept when the cockpit counts equal a freshly opened Moodle table
   and all pages are represented.
2. **No-submission batch — implemented and live-verified.** Build a dry-run from a fresh roster,
   show every affected student, require explicit confirmation when the deadline has not passed,
   refuse stale rosters or existing grades, save once, and verify from a new Moodle page. The first
   live batch saved and independently verified all 32 intended zeroes without touching comments or
   the submitted row.
3. **One-submission vision pilot — live-verified.** Download one image into a private temporary
   directory, bind the draft to its content hash, inspect it against the saved validity gate and
   assignment rubric, and delete the copy after verification. The first artifact was correctly
   identified as a notebook page rather than the required book page. The reusable in-cockpit
   multimodal draft action and teacher-labelled comparison set remain.
4. **Submitted-work batch engine — implemented and live-verified.** Transcribe evidence with the
   fixed Gemini profile, score in deterministic code, bind every reviewed plan to its artifact
   hash, preflight the complete batch before filling any field, save once, and verify every row.
   The persistent in-cockpit edit/approve/needs-attention queue remains to be built.
5. **Verified one-row grade/comment save — implemented and live-verified.** Re-read the row,
   re-download and match the artifact hash, refuse existing values or changed work, submit exactly
   one grade/comment pair once, and verify both from a fresh page. The review UI still needs to
   supply the explicit approval before this reusable writer is exposed in the cockpit.

The first quality gate is a small teacher-labelled set, not a demo that happened to look right:
include clean, wrong-page, missing-name, missing-date, blurry, cropped, late and multiple-file
submissions. Record score disagreement by rubric item and every false pass. Until that evidence is
good enough, MUSAI remains a drafting and triage tool—which is already the useful part.

## Layout

The public repository contains the reusable engine, tests, migrations and runtime help in
`docs/help/`. Local setup guides, operational notes, product plans, handoffs and historical
worksheets are kept separately under `docs/setup/`, `docs/operations/`, `docs/product/`,
`docs/handoffs/` and `docs/archive/`; these private documents remain excluded from git.

Keep credentials and private fixtures under ignored `private/`, and legacy database snapshots
under `backups/legacy/`. Archive completed operational records under `scratchpad/archive/`
and older browser evidence under `screenshots/archive/`, retaining a private path index when
files move. Preserve active grade/recovery manifests and their referenced paths. Regenerable
Python/pytest caches and verified byte-identical copies can be removed; the small vision cache
should be retained to avoid repeat AI requests. Never treat untracked source or migrations as
disposable cleanup.

| path | what lives there |
|---|---|
| `musai/web/` | FastAPI cockpit — routers, the auth gate, ownership dependencies, templates |
| `musai/automation/` | Playwright drivers: backup, restore, gradebook export, messaging, credentials |
| `musai/coursebuild/` | Writers that create, rename, remove, publish and re-order course content |
| `musai/coursedates/` | Reads a course's structure and writes a whole term's due dates |
| `musai/grading/` | Partial-grade engine, curve handling, gradebook ingest |
| `musai/security/` | Fernet vault for delegated credentials; fails closed with no key |
| `musai/jobs.py`, `musai/checklists.py` | Background jobs and the honest waiting component |
| `musai/susai/` | Read-only student assistant (WhatsApp webhook) |
| `tests/` | ~1,190 tests, no network, structurally unable to authenticate anywhere |

## The waiting component

A course restore is a queued job on the Moodle server and takes as long as it takes — often
fifteen minutes. No interface change makes that faster, so the split is: **the user waits under
a second, the job takes what it takes.** A job id returns immediately, a worker thread drives
the browser, and the progress view renders a checklist whose items are ticked *only* by step
messages the job actually emitted.

Items have four states — done, current, pending, and **skipped**: passed without a matching
message, drawn quietly and never ticked, because inventing that evidence is the one thing the
component exists to refuse. Terminal states are three, not two: done, **refused** (nothing
changed, with the reason), and **lost track** (the worker vanished; says nothing about the
remote system, and never invites a re-run). An earlier version generated its step log from
timers — lines that appeared on schedule whether or not anything had happened. A test fails if
that returns.

## Authentication

Google OAuth, restricted to one institutional domain, enforced as **middleware** rather than a
per-route dependency — a rail that depends on the next author remembering to add a decorator is
not a rail. A test registers a route *after* the gate is installed and asserts it is gated
anyway.

It fails closed: missing credentials mean cockpit routes return 503 while the landing page
stays up and names the missing variable. And the domain check alone is not the gate — students
hold addresses in the same domain, so a domain-only rule would admit every student in the
university to the professor's console.

## Setup

### Admin panel

Set `ADMIN_EMAIL` to the owner’s verified Google account. Generate the verifier in a local
terminal with `python -m musai.security.admin_password` and put the resulting
`ADMIN_PANEL_PASSWORD_HASH` in the ignored `.env`. Restart the web app, sign in with the
owner’s Google account, and unlock **Admin** with the password you chose. The panel locks
after 15 minutes or when you sign out. You can also lock it from the panel.

For Replit, put the same hash and `ADMIN_EMAIL` in Secrets. Keep the hash out of GitHub.
The public deploy needs its own `SESSION_SECRET` and the correct HTTPS `APP_BASE_URL`
and OAuth callback. Google account MFA can provide an independent factor for sign-in.

### Diagnostics

Open **Admin → Diagnostics** to review server errors, failed or stalled jobs, and
workflow usage for the last seven days. Pick a date range and download the ZIP to
share the summary and structured events. The export uses an allowlist of diagnostic
fields that excludes course content, identities, prompts, and free-form errors.
Set `DIAGNOSTICS_RELEASE` to the deployed Git commit SHA or a release label to compare
incidents across deployments. Replit Monitoring still handles uptime and resources.

### Course planning

Paste up to 48,000 characters of syllabus text into the **Course Assistant**, or ask it
to plan from a syllabus and choose or drop a text PDF, DOCX, or Markdown file.
Expand the saved checklist by topic and activity
to review the draft material, including quiz answers. Local planning uses the file's
existing text. You can opt in to Gemini to draft new activity content. MUSAI keeps the
plan for review and discards the uploaded file. **Recent requests** keeps up to six
earlier requests available in the same course. Open a saved request or use
**Reuse prompt** to edit it in the composer before sending.

```powershell
py -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python -m playwright install chromium
copy .env.example .env   # then fill in real values
```

## Development and staging

The private [English staging reference](docs/operations/english-staging.md) records the
English I–IV testing/development course mapping, credential source and read-only access
verification. Operational course URLs stay in that local reference. Inspection and
documentation do not authorize course changes or production operations.

The private [production access reference](docs/operations/production-direct-access.md)
records verified direct Moodle access during the portal outage and the implications
for workflows that still depend on the portal.

## Run

```powershell
.\.venv\Scripts\python -m uvicorn musai.web.app:app --reload   # http://localhost:8000
.\.venv\Scripts\python -m pytest -q
```

⚠️ `.env` changes need a **full restart** — `--reload` does not reread it, and the sign-in
values are read once at import.

## License

Not yet licensed. All rights reserved by the author.
