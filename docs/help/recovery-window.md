---
id: recovery-window
title: Open a second chance for a partial
summary: Preserve recorded grades, reopen first-partial work with an 80% late-work scale, and review a separate recovery proposal manually.
applies_to: musai, virtual3
keywords: recovery, late work, second chance, deadlines, parcial, recuperacion
tab: Grades
---

**The simplest second chance is late work.** Ask the Course Assistant, for example *accept late work in
Parcial 1 until the end of the course worth 80%*, and approve the card. It does not need anything on this page.
You can also ask it whether a prepared recovery window is open and when it closes.

The rest of this topic is about a prepared recovery window, which freezes a partial's original grades first.

Open **Grades → Gradebook → Recovery window** (`/courses/{course_id}/recovery`). The page shows the
preserved original grades, original deadlines, recovery closing dates and any manually
prepared proposal. A blank proposal means grading has not been requested; it does not
mean nobody has submitted work.

On-time work retains its original grade. Eligible late work is assessed with the original
rubric and then multiplied by 0.80: a raw 90 earns 72, and a raw 100 earns 80. The maximum
applies to each recovered activity, not the entire partial. Original weights remain unchanged.
Recovery cannot lower an existing grade. A zero does not prove that a student missed the
deadline: submitted work that earned zero must be distinguished from missing work.

The local runner prepares the immutable original-grade snapshot, reads live Moodle settings,
and opens only mapped Partial 1 activities. Assignments retain their due date and receive a
new cutoff; quizzes receive a new close date. Original deadlines remain preserved in MUS+AI.
The closing date comes from the live Exam 2 settings, not a guessed semester calendar.
Assignment forms may close a few minutes earlier because they accept five-minute intervals;
the page shows the effective time for each activity.

Opening is currently a local-runner workflow, not a button in this page. Quiz attempt limits
and grading methods remain unchanged: this window does not grant extra attempts to students
who already used theirs. Availability restrictions need to be checked by the runner.

Grading is manual. There is no scheduled grading or upload trigger. After Partial 2 closes,
request recovery grading and review the resulting proposal before changing any official grade.
The runner accepts reviewed raw-score evidence with submission timestamps and original
submission status. It does not yet automatically extract quiz attempt evidence into proposals.
Workbook visual interpretation reuses the existing Gemini 3.5 Flash-Lite evidence/cache
pipeline; dates, eligibility, penalties and totals are deterministic. Never apply the penalty
twice to a score already reduced by 20%.

Preparing or opening recovery does not update Moodle grades or SEGA. Existing SEGA values
remain the recorded first-window grades. A later grade replacement requires its own reviewed
workflow; the existing SEGA writer refuses conflicting grades and must not be bypassed.
