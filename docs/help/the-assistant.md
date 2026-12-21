---
id: the-assistant
title: The assistant — what it can answer and what it cannot do
summary: Read-only grade and activity analysis, possible disengagement between partials or exams, and MUS+AI help. It cannot change records or confirm withdrawal from grades alone.
applies_to: musai
keywords: assistant, ai, chat, ask, analyst, questions, help, what can you do, participation, desertion, dropout, disengagement, exam, deserción
---

In each course's **Course Assistant**, the prompt box on the course's first tab. Ask about your groups in
English or Spanish. (The separate assistant page was retired on December 21, 2026: the course chat answers
the same questions, and it can also make changes, each one on a card you approve.)

## What it can answer

**Your gradebook.** How a group is doing, per partial: how many are graded, how many passing,
the mean, the spread. Whether a group is improving between partials. One student's grades across
every partial and their course total. Who is at risk in a group.

Ask, for example, “How did student 123456 do in each activity in Parcial 1?” The assistant
can read individual activity percentages, their recorded dates, and draft/review status.
These are locally recorded grades, not a fresh read from Moodle. Missing grades are unknown,
not zero. Activity scores use 0–100; partial totals use 0–10.

Ask “Who had activity in Parcial 1 but may have stopped participating in Parcial 2?” or
“Compare Exam 1 and Exam 2 across my groups.” The assistant compares individual activity
grades across your groups in one lookup and can show each student's underlying activity
scores. It reports the selected activities, the last gradebook import date, and groups
without enough mapped activities to compare. You can specify a group or a previous semester.

This is a **screen for possible disengagement**, not confirmed desertion. A positive earlier
score followed by complete zero scores on the selected later activities is reported separately
from missing or unreviewed later evidence. A zero can still represent an attempted exam;
missing grades are unknown. Unsaved AI/manual proposals and grades needing review are excluded
from the inference. Imported Moodle scores remain usable even when stored with draft status.
Historical students with grades in your course are included and marked if absent from the
current local roster. That absence does not confirm an official withdrawal.

Grades alone cannot establish attendance or who took an exam: that requires attempt,
submission or official enrollment evidence. Record dates are not submission dates, and
later activities may still be ungraded or not yet due. The import date is the local ingestion
date; older or recovery-protected grade records may remain. These comparisons use existing
local data and do not refresh Moodle or change any records. Long result lists are paginated.

**MUS+AI itself.** What the app can do, how a screen works, what a button does — from a set of
help topics like this one. That is where this page came from.

## Two things it cannot do

**It cannot change anything.** Every tool it has is read-only, at the database level, not by
policy. There is no write path for it to reach: it cannot alter a grade, publish content, send a
message or touch a course. This is structural — turning it off is not a setting.

**It cannot see anyone else's data.** Its tools are bound to your professor account before your
question is even sent. Ask about a group code that belongs to a colleague and it answers *"you
have no group X"*. It is not filtering their answer out of a larger one — it never had it.

## When it does not know

For a question about MUS+AI, the assistant answers only from a help topic it has just read, and
cites which one. If no topic covers your question, **it says so and stops.**

That refusal is the feature. A wrong number you can sanity-check; a confidently wrong procedure
sends you to a button that does not exist, or tells you something destructive is safe. If you
get "no topic covers that", the answer genuinely is not written down yet.

Its help topics are also filtered to your Moodle. See `which-moodle-you-are-on`.

## What it costs

The open page remembers up to six successful exchanges, capped at 12,000 characters, with
at most 6,000 characters per retained answer. Older exchanges are dropped with a notice;
repeat the student or group if it was in older context. Refreshing starts a new conversation.
Context expires after two hours of inactivity. MUS+AI does not save the conversation in its
database, cookies, or browser storage.

Enter sends; Shift+Enter inserts a new line. Your message appears immediately and the input
clears. You can send up to three follow-ups while a response is loading. They run in order,
one at a time, using preceding answers. On an error, remaining queued messages are not sent;
their text stays visible so you can copy and resend it. Messages are limited to 2,000
characters. Existing request, token, and spending limits still apply.

About a tenth of a cent per question, metered against your monthly allowance. There is a daily
limit as well, which exists to catch a runaway loop rather than a busy afternoon. See
`usage-and-cost`.

## What is recorded

That you asked, and which tools ran — for example `student_status`. **Not what you typed.** The
question text is never stored, so nobody can read your questions back, including whoever
administers MUS+AI.
