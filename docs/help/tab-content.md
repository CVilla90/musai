---
id: tab-content
title: Course Hub — edit your Moodle course home page
summary: Fill in a form, press Guardar y ver, then publish. Republishing edits the same block in Moodle instead of stacking a second copy.
applies_to: musai
tab: Course Assistant
keywords: hub, content, home page, course page, whatsapp link, publish, portada, contenido
---

At `/courses/{course_id}/hub`. This is the course's home page — the block students see at the
top of the course — written as a form instead of as HTML.

Open Course Hub from Course Assistant when the link is available. Editing the form uses no AI
budget.

## Two scopes on one form

- **Your profile** — typed once and reused across all your courses: your name, your role, your
  photo, your WhatsApp number, a short bio, what students can expect from you, how to ask you
  for help, your institution and its logo.
- **This group** — different per course: the course title and tagline, **this group's WhatsApp
  invite link**, the content badge, a description, the temario per parcial, the weighting, where
  to find things, the page language and the colour.

The WhatsApp *group* link is per course and the WhatsApp *number* is on your profile. That split
is the whole reason the form has two halves: your number is the same everywhere, and a group
link that ends up on the wrong course sends students to somebody else's chat.

Your phone number is written in exactly one place — the profile field — and appears in exactly
one place on the page, under contact. It is not repeated anywhere else.

## Language

The **Idioma de la página** choice changes the fixed headings (Contenido, Ponderación…), not
what you wrote. In *Bilingüe*, English goes first with Spanish underneath in smaller, quieter
type — and you can do the same inside your own text by writing `English ~~español~~`.

## Saving and publishing

**Guardar y ver** saves both scopes and shows you the preview. Then publish.

**Publish sends what is saved, never what is merely typed into the form.** If you edited a field
and did not save, that edit is not in what goes out.

**Publicar en Moodle** saves the page to Moodle. Republishing updates the same page in place.
MUS+AI asks for explicit approval before replacing a page written outside MUS+AI.

## Change it from the Course Assistant too

Ask in the course's chat, for example *change the WhatsApp group link to https://chat.whatsapp.com/…* or
*cambia el color de la portada a verde*. The card shows each field before and after, and says when a field is
part of your profile (your name, photo, WhatsApp number: every course's home page shares them). **Approve and
publish** saves the change here and publishes this course's home page in Moodle. A top section written outside
MUS+AI is never replaced from the chat: publish it from this page, which asks for that approval.

## After publishing, look at the course

Moodle renders what it stores; the two are not the same thing. In particular a course-level
filter can rewrite your markup at display time — see `moodle-course-settings-that-bite`.
