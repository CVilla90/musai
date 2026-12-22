---
id: getting-started
title: Your first morning with MUS+AI
summary: Sign in, store your Moodle password, map your courses — in that order, because each step needs the one before it.
applies_to: musai
tab: Overview
keywords: start, setup, first time, onboarding, new user, begin
---

Four steps. Each one needs the one before it, so the order is not a suggestion.

## 1. Sign in

Open MUS+AI and press **Sign in with Google**. Use your `@uach.mx` account. Nothing else is
accepted — see the `who-can-sign-in` topic.

The first time you sign in, MUS+AI creates your professor record. You will land on an empty
cockpit: no courses yet, because it has not looked at Moodle on your behalf.

## 2. Store your Moodle password

Go to `/settings`. Under **Passwords**, enter your Moodle username and password and save.

You have to do this, and it is worth understanding why before you do. Moodle gives a teacher
no API token, no app password and no way to delegate — so the only way for MUS+AI to act as you
is to type your password into the login form the way you would. That means MUS+AI can read this
password back. The `passwords-and-what-musai-can-read` topic says exactly what that means and
what protects it.

Press **Test this password** afterwards. That signs in, checks your dashboard renders, and
signs out. It writes nothing.

## 3. Map your courses

Go to **Settings → Moodle spaces**. Choose **Individual Moodle spaces** and check the ones you
teach in (virtual3, aulas1…), or choose **Campus Virtual** to read all courses it indexes for the
current period. Every tool works either way: Campus Virtual is only an index.
Press **Save and refresh courses**. MUS+AI reads each selected course list and reports the
result in Settings. Choose **See my courses** to return to the cockpit.

The refresh reads Moodle and adds or updates course records in MUS+AI. Existing local courses
are kept when a source is unavailable or its course list changes.

MUS+AI reads each course's group from its name in Moodle. If the name doesn't say it, the course's
**Overview** asks you to write the group and subject as SEGA shows them. Until then everything
works except SEGA.

## 4. Open one course

Click a course card to open **Course Assistant** and ask for what you need. **Scheduled** shows
what MUS+AI will do on its own, and **History** what it did. Pages with buttons, such as
**Overview**, **Dates** and **Gradebook**, are hidden until you turn them on in
**Settings → Tabs**. See `tab-overview`.

## What you do NOT need to do first

You do not need to store your SEGA password until you are ready to upload grades, and you do
not need to import a gradebook until you want grades computed. MUS+AI will tell you what is
missing on the Overview tab of each course rather than making you guess.
