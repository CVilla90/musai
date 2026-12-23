---
id: moodle-question-bank
title: Build a quiz from the question bank and import questions
summary: Add new, saved or random questions to a Moodle quiz, and import many at once from a text file (GIFT or Aiken).
applies_to: virtual3, aulas1, capacitacion
keywords: moodle, quiz, question bank, random, import, gift, aiken, build, banco de preguntas, importar, preguntas, aleatoria, crear examen
---

## Add questions to a quiz

1. Open the quiz and choose **Preguntas**.
2. Press **Añadir** and choose one:
   - **una nueva pregunta**: write it now;
   - **del banco de preguntas**: reuse saved ones;
   - **una pregunta aleatoria**: Moodle picks from a category, so each student may get a different one.
3. Set how much each question is worth, and the quiz's **Calificación máxima** at the top.

## Import many at once

1. In the quiz or the course open **Banco de preguntas**, and in its menu choose **Importar**.
2. Choose the format: **Formato GIFT** or **Formato Aiken**.
3. Under **General** choose the category that will receive them.
4. Add the file and press **Importar**, then **Continuar**.
5. Add them to the quiz with **del banco de preguntas**.

**Aiken** is the simplest, for multiple choice only:

    What is the capital of Chihuahua?
    A. Delicias
    B. Chihuahua
    C. Parral
    ANSWER: B

**GIFT** also does true or false, short answer, matching and numbers. Leave a blank line between questions:

    She ___ to school every day. {=goes ~go ~going}

    The Earth is flat. {F}

## Mind this

- Save the file as plain text in **UTF-8**, or accents and ñ arrive broken. A Word document doesn't work.
- In Aiken, the letters and the word ANSWER must be in capitals.
- Once a student has attempted the quiz you can't add or remove questions.

## In MUS+AI

Attach a reading or your questions to the Course Assistant and ask *make a quiz from this*. It arrives hidden, for you to check.

Moodle's own guide: [Import questions](https://docs.moodle.org/503/en/Import_questions) · [GIFT format](https://docs.moodle.org/403/en/GIFT_format) · [Aiken format](https://docs.moodle.org/503/en/Aiken_format)
