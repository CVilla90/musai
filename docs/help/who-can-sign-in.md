---
id: who-can-sign-in
title: Who can sign in, and what you can see once you do
summary: Only @uach.mx staff accounts, through Google, after the owner accepts your pilot request. You see your own courses and nobody else's.
applies_to: musai
keywords: sign in, login, access, permissions, privacy, students, colleague, who can see, request, pilot, approval
---

## Getting in

MUS+AI has no password of its own. Sign-in is Google, and it accepts one kind of account:

- the address must be `@uach.mx`;
- Google must have verified it;
- it must not be a student account. Student addresses at UACH are a letter followed by digits
  (`a123456@uach.mx`), and those are refused by shape, because the domain alone does not keep
  students out — they have `@uach.mx` addresses too.

MUS+AI is in a pilot, so the first sign-in sends a request instead of opening the cockpit. You
see a "request sent" page until the owner accepts it in the admin panel; after that, signing in
takes you straight to your courses. If the owner removes your access, you see that same page
again, and your courses and data stay in place.

## What you can see

Your own courses. Nothing else.

Every course in MUS+AI has an owner, and every screen, download and AI answer is filtered to the
courses you own. Asking the assistant about a group code that belongs to a colleague returns
"you have no group X", not their numbers — even when you and they teach group codes with the
same name, which is normal at FCCF.

A course with no owner belongs to nobody. If a course you expect is missing, go to
**Settings → Moodle spaces**, select its Moodle source, and choose **Save and refresh courses**.

## What students can see

Nothing. Students never sign in to MUS+AI. The student-facing side of this system is SUSAI, a
separate WhatsApp assistant in its own process, and it is read-only.

## What MUS+AI itself can reach

MUS+AI acts as *you*, with the password you stored, so in Moodle and SEGA it can reach exactly
what you can reach and no more. It has no institutional account and no elevated access. See the
`passwords-and-what-musai-can-read` topic.
