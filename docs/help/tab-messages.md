---
id: tab-messages
title: Messages — send a Moodle message to selected students
summary: Select individual students or the whole group, confirm your message, and check Moodle’s delivery receipts.
applies_to: musai
tab: Messages
keywords: message, mensaje, send, enviar, students, moodle message, recipients, delivery history
---

Open **Messages** in the course at `/courses/{course_id}/mensajes`. Select the students you want
to reach by name and matrícula. Search by either field. **Select all matches** selects the
visible results, and previous selections stay checked as you search. **Select all students**
selects the whole imported roster when the search is empty. Import the Moodle gradebook to
load or refresh the list.

Write your message, verify the recipients, and check **I confirm these recipients and this
message** to enable **Send message**. Changes to the selection or text clear the confirmation,
and each send starts a new form. MUS+AI signs in with the Moodle account saved under
**Settings → Passwords**. It verifies each selected student against the current Moodle roster.
For a whole-group send, it also checks that the two rosters agree.

**Message history** shows what you wrote, whom you selected, and which deliveries Moodle
confirmed. A repeat submission returns the original receipt. For 12 hours, MUS+AI blocks
matching messages to the same recipients. If a send may have reached Moodle but its outcome
is unknown or partial, verify Moodle’s sent messages before trying again.

## Course inbox

Select **Refresh inbox** below the history. MUS+AI checks the latest 100 incoming Moodle messages and shows up to 25 from students on both the imported course roster and the current Moodle roster. Newest messages appear first. If a student is in multiple groups you teach this semester, their group badges appear next to the message. You can also ask the Course Assistant to check the inbox for a specific group.
