---
id: grade-workbook-submissions
title: Grading photographed workbook submissions
summary: MUS+AI inventories the assignment first, transcribes visible workbook evidence with Gemini, scores with fixed code, and verifies every approved Moodle write.
applies_to: virtual3
tab: Grades
keywords: workbook, photo, pdf, gemini, ai grading, feedback, rubric, submission, activity grader
---

Open **Grades → Grading** (`/courses/{course_id}/grader`) and choose the workbook assignment.
The safe sequence starts with a fresh read of Moodle: instructions, deadline, maximum points,
complete roster, submission state, existing grade, feedback and file metadata. No student file is
sent to a model during this inventory.

## How the submitted-work pipeline works

1. MUS+AI downloads only the submitted files into a private temporary directory and records each
   file's content hash.
2. MUS+AI looks for structured evidence in its private content-addressed cache. On a miss, one
   bounded Gemini 3.5 Flash-Lite call transcribes the visible evidence. It checks the requested
   page, handwritten name/date, legibility and answers, and marks blurry or ambiguous fields as
   uncertain. The cache key includes the file hashes, reference, model, prompt and rubric version.
3. Deterministic code applies the saved validity gates, answer key and rubric. The model cannot
   change points or arithmetic. Feedback stays to one short reason for the result.
4. A reviewed draft is bound to the student row, current grade/comment, assignment maximum and
   file hashes. Anything that changed makes the writer refuse the batch.
5. The draft is checkpointed after every student. Restarting the same run resumes unchanged rows,
   and cache hits use zero new AI tokens. The report shows calls, cache hits and token counts.
6. The writer preflights every approved row before filling any field, saves Moodle's quick-grading
   form once, then opens a fresh page and verifies every grade and comment. Temporary student files
   are deleted after verification.

By default, only exceptions need a person: uncertain or unreadable evidence, the hard wrong-page
gate, or a mismatched identity. A merely missing name or date receives the configured deduction
without creating ceremonial review work. Existing grades still require an explicit regrade; MUS+AI
does not silently replace a teacher's later edit.

## Partial 1 mapping

For the measured English workbook scheme, activities under the First Term section are **General**,
the photographed workbook assignment is **Special**, and the first-term multiple-choice exam is
**Exam**. With weights 60%, 20% and 20%, MUS+AI calculates:

`general activity average × 0.60 + workbook × 0.20 + exam × 0.20`

Missing activities count as zero. Refresh the gradebook again after Moodle verification so the
The Grades dashboard and SEGA grade review use the saved results.

The Activity grader screen currently exposes inventory and the guarded no-submission batch. The
submitted-work engine, cache and resumable workflow service have been live-verified or regression
tested; their persistent edit-and-approve queue is still being added to the cockpit.

## Reusing a vision profile in another course

The current page-12 profile carries a fixed reference image, answer key, validity gates and rubric.
Use it in another group only when the live Moodle instructions prove that group has the same
assignment. A different workbook level or page needs its own clean reference, answer key and tests.
MUS+AI must never derive the official key from student submissions.

A model run does not train or fine-tune Gemini. MUS+AI learns the reusable parts by recording the
teacher-approved key and rubric in deterministic code, retaining an evidence-bound draft, and adding
regression cases for clean, wrong-page, missing-name, missing-date, blurry, cropped and multi-file
submissions.

One timing edge case matters across groups: a row can receive a no-submission zero and later acquire a
file. That is an explicit regrade. MUS+AI binds the new draft to the exact existing zero and comment,
then refuses if either changes before the submitted work is saved.
