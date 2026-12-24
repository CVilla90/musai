---
id: the-assistant
title: The Course Assistant — what it answers, what it changes and what it keeps
summary: Questions about a course, its grades, dates, exams and past changes, plus MUS+AI help. Changes wait on a card for your approval. Grades alone never confirm a withdrawal.
applies_to: musai
keywords: assistant, ai, chat, ask, actions, acciones, without ai, sin ia, forms, formulario, ai used up, chart, graph, pie, gráfica, pastel, distribución, analyst, questions, help, what can you do, participation, desertion, dropout, disengagement, exam, deserción, history, changes, what did I change, qué cambié, historial, privacy
---

In each course's **Course Assistant**, the prompt box on the course's first tab. Ask about your groups in
English or Spanish. (The separate assistant page was retired on December 21, 2026: the course chat answers
the same questions, and it can also make changes, each one on a card you approve.)

## What it can answer

**Your gradebook.** How a group is doing, per partial: how many are graded, how many passing,
the mean, the spread. Whether a group is improving between partials. One student's grades across
every partial and their course total. Who is at risk in a group.

While a partial has not been computed, its grades are estimates from the activities graded so far, the same the
Gradebook page shows, and the assistant says so. If MUS+AI has never read a group's Gradebook, the assistant reads
it from Moodle first (under a minute) and then answers.

**Charts.** Ask for one, such as “a pie chart of how many got at least 70%” or “show me how grades are spread in
Partial 1”. MUS+AI draws it from your Gradebook, not the AI: who reached a mark, how grades are spread, the average
in each partial or in each activity, and your groups side by side. It stays closed under the answer: press **Show
chart** (*Ver gráfica*) to open it, and **Data** (*Datos*) inside for the numbers.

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

**What you changed, and when.** Ask “What did I change last week?”, “¿Envié el Parcial 1 a SEGA?” or
“When did I last change the dates?”. The answer comes from MUS+AI's own record of what it did and verified in this
course: content, dates, home page, grades, partials, weights, messages, backups and restores. It covers up to
200 days. Something you changed by hand in Moodle or SEGA is not in that record.

**Special exams and backups.** Who is registered for the Extraordinario or the Título de Suficiencia and their
exam grades, and which backups of your courses MUS+AI keeps.

**MUS+AI itself.** What the app can do, how a screen works, what a button does, from a set of
help topics like this one.

## What it can change

Each change waits on a card that shows exactly what will happen. Nothing is written until you approve it. See
`course-assistant-content` for the full list. A question never changes anything: the tools that answer questions
can only read.

It cannot confirm grades in SEGA. MUS+AI saves them there as a draft, and you confirm them yourself.

**It cannot see anyone else's data.** Its tools are bound to your professor account before your
question is even sent. Ask about a group code that belongs to a colleague and it answers that you have no such
group.

## Without AI

**Actions** (*Acciones*), next to the message box, does the common changes with a short form instead of a sentence: move
dates, more time for one student, update the Gradebook, compute a partial, change weights, write to students, show or
hide, and back up the course. The forms never use your AI allowance. What follows is the same as when you ask in words:
a card with what will change, and nothing is saved or sent until you approve it.

When the AI can't be used (your usage ran out, there is no connection, or it is paused), a warning at the top right says
why. If you write a request then, the chat opens the form it seems to ask for. A partial, an activity or a student you
wrote by full name is already chosen; check it, and fill in the date yourself.

These still need the AI: questions, new content, grading written work, and requests with several changes at once.

## When it does not know

For a question about MUS+AI, the assistant answers only from a help topic it has just read. If no topic covers
your question, it says so and stops.

## What is kept

Your requests and the answers are saved in MUS+AI with your account, so the conversation is still there when you
come back to the course. Never type a password in the chat. Attached files are deleted a day after you send them.

Questions and changes use your AI allowance, and there is a daily limit. See `usage-and-cost`.
