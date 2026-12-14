---
id: upload-grades-to-sega
title: Getting grades into SEGA
summary: MUS+AI checks a complete matrícula-bound dry run, then its explicitly authorized save-only runner can enter the grades and verify them without confirming.
applies_to: musai
tab: Grades
keywords: sega, upload, subir calificaciones, confirmar, guardar, dry run, diff, parcial
---

Be clear about what MUS+AI does here, because it is less than people assume.

## What MUS+AI does

It computes each student's partial grade, applies whatever curve, override and extra credit you
decided, and shows you **Review SEGA grades** at
`/courses/{course_id}/partial/{partial_id}/dryrun`.

That page signs in to SEGA as you, opens the group, selects the evaluación, reads the grade
table that is there now, and diffs it against what MUS+AI computed — per student, side by side.
It is read-only, so it is safe to run even when the grading window is closed.
When every matrícula is present and readable, MUS+AI marks the local partial rows as dry-run
checked so the dashboard records that the comparison happened.

## Saving after the dry run

The separate local save runner requires the exact group and evaluación plus an explicit operation
token. It reopens SEGA, refuses any roster mismatch or changed existing value, selects grades by
matrícula, requires the saved evaluation date in `DD/MM/YYYY` format, and targets only the exact
evaluación-specific *Guardar Cambios* button once. It then opens a new browser session and verifies
every saved value before marking the MUS+AI dashboard as saved.

The cockpit page remains a review surface; it does not start the live save by itself.

For several groups, the local `musai.automation.sega_batch` runner reuses one authenticated
upload session. Each group still gets a separate context and login for verification. That fresh
snapshot also supplies the final comparison, avoiding a redundant login and table read.
The runner defaults to dry-run; saving requires `--apply` and an exact save token for every group.
Its manifest skips unchanged completed groups, refuses uncertain-save retries and records compact
progress while keeping detailed browser logs in a separate file. Student matching, current-value
checks and per-student selection checks are retained.

SEGA requires an evaluation date. If the date field is blank, it refuses the save before sending the
grade request. Use the date supported by the course's own Partial 1 activity deadlines; do not copy a
date from another group without checking it.

## Why it is built that way

Saving a grade in SEGA is reversible. **Confirming it is not** — that is the moment a number
becomes the student's official record. A program that can confirm a grade is a program that can
make an irreversible academic decision with nobody in the room, and no amount of confirmation
dialogs changes that.

The save path requires an explicit human action and reaches only the evaluación's own *Guardar
Cambios*. Confirming stays a person's job.

## Reading the dry-run diff

Check three things before you type anything into SEGA:

1. **The count.** Does the number of students match the group?
2. **The rows that differ.** A row that changed is either something you did on purpose (a curve,
   an override) or something you did not.
3. **SEGA blanks.** A row marked *blank* means the SEGA dropdown has no grade selected yet; the
   MUS+AI column beside it is the value ready to type. This is different from an unreadable locked
   row, which the dry-run reports separately.

MUS+AI converts its normalized FCCF group code to the shorter label displayed by SEGA at the
browser boundary. For example, an internal `1-LED-A` course is searched as `1ED-A`; the matrícula
still provides the student-by-student identity check.

If a save attempt has an unknown outcome, do not run it again. First run this read-only comparison to
learn whether SEGA saved none, some or all rows. Only a complete fresh match changes the MUS+AI
dashboard status to saved.
