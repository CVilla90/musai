---
id: tab-overview
title: The course workspace and its seven tabs
summary: Every course page has the same seven tabs and the same header, so you always know which course a button belongs to.
applies_to: musai
tab: Overview
keywords: tabs, workspace, course page, navigation, sections, where is
---

Open a course from the Cockpit to land on **Course Assistant**. The workspace header shows
the group code and the course name Moodle uses.

Use the course tabs under the header.

| tab | address | what it is for |
|---|---|---|
| **Course Assistant** | `/courses/{course_id}` | course plans, activity creation, and links to authoring tools |
| **Overview** | `/courses/{course_id}/overview` | what MUS+AI holds for this course, and what is missing |
| **Activities** | `/courses/{course_id}/activities` | which partial each activity counts towards |
| **Dates** | `/courses/{course_id}/cronograma` | set availability dates on everything at once |
| **Grading** | `/courses/{course_id}/grades` | partials, Activity grader, and SEGA grade review |
| **Management** | `/courses/{course_id}/transfer` | back this course up, restore an archive into it |
| **Messages** | `/courses/{course_id}/mensajes` | send a Moodle message to selected students or the whole group |

Each tab uses a distinct accent. Depending on the Moodle space, a tab may show either the available tools or a preview of the planned workflow.

## What the Overview tab tells you

It is the honest inventory: what MUS+AI has read from this course and what it still needs before
it can help. Typically that is one of

- no Moodle id — the course was created by hand and has never been mapped;
- no activities read yet — go to **Activities** and press **Read the course**;
- no gradebook imported — go to **Grading** to refresh it;
- activities read but not assigned to a partial — the grade engine cannot run until they are.

It also links to the **Course Builder**, the AI writing surface described in
`build-content-with-ai`.

## The student count is a date, not a fact

If the Overview shows a student count, it is the size of the last gradebook file MUS+AI read,
with the date it read it. It is not a live count of who is enrolled today. A course that says
"10 students" may well have 30 — it means the file is old, not that the course shrank.
