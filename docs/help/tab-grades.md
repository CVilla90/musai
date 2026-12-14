---
id: tab-grades
title: Grades — computing a partial, curving it, and checking it before SEGA
summary: The exact machine grade is never touched. A curve or an override sits on top of it and produces the final grade that uploads.
applies_to: musai
tab: Grades
keywords: grades, partial, parcial, curve, curva, override, extra credit, sega, compute, calificaciones
---

Open the course’s **Grades** tab. **Grading** opens the activity grader, where you can filter by who grades the work, grading period, category, and grading status. **Update status** reads Moodle’s submission and grading counts for the quizzes and assignments in the current view.

**Gradebook** at `/courses/{course_id}/grades` opens in **Summary**, with one row per student and a grade column for each period. Select a period to see its weighted activities. **Detailed** shows the activities and period totals, followed by the course final and the standalone exams. Search by name or matrícula, filter by grade status, and click a heading to sort. Use the pin beside a heading to keep that column visible as you scroll. **Gradebook tools → Manage grade periods** opens the SEGA review and other grading actions.

Use the filters to find the activities you want to grade. **Grade selected activities** scores pending work, saves points in Moodle, and imports the official grades into Gradebook. It uses the available criteria or a default when no criteria are found. Any private grading notes appear in Gradebook. **Preview SEGA grades** lets you review the Gradebook values for one or several grading periods.

## Two numbers per student, and they never overwrite each other

- **exact** — what the machine computed from the activity grades. It is never modified.
- **final** — exact, plus whatever you did on top: a curve, a manual override, extra credit.
  **This is the number that uploads to SEGA.**

Keeping them separate is the point. You can always see what the raw result was, and you can
always get back to it.

## How exact is computed

In **Weights** at `/courses/{course_id}/weights`, select a grading period and enter the
percentage for each category. MUS+AI averages the activities in each category and multiplies
that average by the category's weight. Default uses the remaining percentage for activities
without a category weight. MUS+AI totals the contributions and converts the result to the
0–10 scale. Use **Recompute exact** after changing weights or activity mappings to refresh the
saved values for SEGA.

For English at FCCF the three partials are *Parcial 1*, *Parcial 2* and *Examen Final
Ordinario*, and the course total weights them 30 / 30 / 40. Passing is 7.0.

## The buttons on a grade sheet

- **↻ Recompute exact** — recalculates from the imported activity grades, keeping each row's
  existing curve mode.
- **Auto-curve** — applies the standard curve to every row you have not touched by hand.
- **↺ Clear all** — discards every curve and override in this partial; everybody back to exact.
- **Save grade** on a row — a manual override for one student. Leave it blank to clear it.
- **Save extra** on a row — additive extra credit, e.g. for cultural participation. Blank or 0
  clears it.
- **↺ reset to exact / auto-curve** on a row — puts one student back.

## The standard curve

Square root: `final = √(exact ÷ 10) × 10`. It preserves the order of the class, helps the
weakest most, barely moves the top, and clears genuine borderline students. Grades are clamped
to between 0.1 and 10.

A curve is a group-level, explicit decision. It is visible on the sheet, per student, and
reversible in one click — never a hidden adjustment inside the calculation.

## Before SEGA

**Review SEGA grades** shows which numbers would be uploaded for each student,
against what is there now. Read it before uploading. See `upload-grades-to-sega`.

## If the numbers look wrong

Almost always one of three things, in this order of likelihood:

1. the gradebook is stale — refresh it from Grades → Gradebook;
2. an activity is not mapped to a partial, so it is not in the average;
3. an activity is mapped to the wrong category, so it is weighted
   wrongly.
