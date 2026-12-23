---
id: tab-overview
title: The course workspace and its tabs
summary: Every course has three tabs — Course Assistant, Scheduled and History. The other tabs are hidden until you turn them on in Settings.
applies_to: musai
tab: Overview
keywords: passing grade, minimum grade, calificación mínima, aprobar, posgrado, maestría, licenciatura, tabs, workspace, course page, navigation, sections, where is, hidden tab, missing tab, show tabs, scheduled, history
---

Open a course from the Cockpit to land on **Course Assistant**. The workspace header shows
the group code and the course name Moodle uses.

Three tabs are always in the menu.

| tab | address | what it is for |
|---|---|---|
| **Course Assistant** | `/courses/{course_id}` | ask for anything: content, dates, grades, messages, backups, questions |
| **Scheduled** | `/courses/{course_id}/scheduled` | what MUS+AI will do on its own; change or cancel it here |
| **History** | `/courses/{course_id}/history` | what MUS+AI did in this course, day by day |

The Course Assistant does what the other tabs do. If you prefer a page with buttons, choose
**More tabs** in the menu, or go to **Settings → Tabs** (`/settings`), check the ones you want
and press **Save**. They then appear in every course. Unchecking one only hides it: nothing is
deleted. A link in the chat can still open a hidden tab.

| tab | address | what it is for |
|---|---|---|
| **Overview** | `/courses/{course_id}/overview` | what MUS+AI holds for this course, and what is missing |
| **Activities** | `/courses/{course_id}/activities` | which partial each activity counts towards |
| **Weights** | `/courses/{course_id}/weights` | how much each category counts in each period |
| **Dates** | `/courses/{course_id}/cronograma` | set availability dates on everything at once |
| **Grades** | `/courses/{course_id}/grader` | grade activities and review the drafts |
| **Gradebook** | `/courses/{course_id}/grades` | every mark in one table, partials, and SEGA grade review |
| **Management** | `/courses/{course_id}/transfer` | back this course up, restore an archive into it |
| **Messages** | `/courses/{course_id}/mensajes` | send a Moodle message to selected students or the whole group |

Each tab keeps its own color. Depending on the Moodle space, a tab may show either the available tools or a preview of the planned workflow.

## Canceling something scheduled

Open **Scheduled**, choose **Cancel it** on the card, read what will not happen, and choose
**Yes, cancel it**. It also leaves the course's date plan, so it does not come back the next time
a date changes. To move it or change it, choose **Change it**: the Course Assistant opens with
the request started, and shows a card to approve. Work that already started can't be canceled.

## What the Overview tab tells you

It is the honest inventory: what MUS+AI has read from this course and what it still needs before
it can help. Typically that is one of

- no Moodle id — the course was created by hand and has never been mapped;
- no activities read yet — go to **Activities** and press **Read the course**;
- no gradebook imported — go to **Grading** to refresh it;
- activities read but not assigned to a partial — the grade engine cannot run until they are.


## The passing grade

At UACH an undergraduate course is passed with **7** and a graduate one with **8**. MUS+AI uses 8 when the course's
name in Moodle says *maestría*, *doctorado* or *posgrado*, and 7 for the rest. If that is wrong for your course, open
**Overview → Passing grade** (*Resumen → Calificación mínima aprobatoria*), choose the program and press **Save**. The
number of students passing, the *Passing* and *Below passing* filters of the Gradebook, the colors of the exported
file and the assistant's answers all follow it. No grade changes. Next term, a new course of the same subject starts
with your choice.

## The student count is a date, not a fact

If the Overview shows a student count, it is the size of the last gradebook file MUS+AI read,
with the date it read it. It is not a live count of who is enrolled today. A course that says
"10 students" may well have 30 — it means the file is old, not that the course shrank.
