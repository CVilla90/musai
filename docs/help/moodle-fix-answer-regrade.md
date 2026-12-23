---
id: moodle-fix-answer-regrade
title: Fix a wrong answer key and grade the quiz again
summary: Correct the question in Moodle, then use Re-calificar intentos so attempts already sent get the right mark.
applies_to: virtual3, aulas1, capacitacion
keywords: moodle, quiz, wrong answer, answer key, regrade, question, examen, respuesta incorrecta, clave, recalificar, re-calificar, corregir pregunta
---

Fixing the question does not change marks already given. You need both steps.

## 1. Fix the question

1. Open the quiz and choose **Preguntas**.
2. Click the question's name, correct the right answer or its value, and save.
3. Back on **Preguntas**, the version menu beside the question should say **Siempre la más reciente**. If it shows a fixed version (v1, v2), choose the new one; Moodle grades again with the version chosen there.

## 2. Grade the attempts again

1. Choose **Resultados**. You land on **Calificaciones**.
2. Press **Re-calificar intentos...**
3. Try **Corrida en seco** first: it shows what would change and changes nothing.
4. If it looks right, press **Re-calificar ahora**.

## Mind this

- Don't add or remove answer options in a question students already answered. Moodle can't match their answers and that attempt can't be graded again. Change which option is correct instead.
- Marks you wrote by hand on an attempt stay as you left them.
- Once somebody has attempted the quiz, Moodle doesn't let you add or remove questions. To cancel a bad question, set its mark to 0 on **Preguntas**, or accept every option as correct.
- Moodle updates its gradebook by itself. In MUS+AI, refresh the gradebook afterwards.

Moodle's own guide: [Quiz grades report](https://docs.moodle.org/402/en/Quiz_grades_report) · [Quiz FAQ](https://docs.moodle.org/405/en/Quiz_FAQ)
