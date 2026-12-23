---
id: moodle-hide-lock-grades
title: Hide or lock a grade, or leave an activity out of the total
summary: Keep a grade from students until you are ready, stop it from changing, or take an activity out of Moodle's course total.
applies_to: virtual3, aulas1, capacitacion
keywords: moodle, hide grade, lock, exclude, weight zero, gradebook, ocultar calificación, bloquear, excluir, no contar, libro de calificaciones
---

All of it is in **Calificaciones** → **Configuración del Libro de Calificaciones**. On the activity's row open the menu under **Acciones**.

## Hide it from students

Press **Ocultar**. You still see it; students don't.

**Quizzes don't offer it.** What students see of a quiz is set in the quiz: **Configuración** → **Opciones para la revisión por el alumno**. Untick **Calificación** for the moments when they shouldn't see it.

To publish on a date, choose **Editar elemento de calificación**, press **Mostrar más** and use **Permanecer oculto hasta**.

## Lock it

Press **Bloquear**. The grade stays as it is, even if you grade the activity again. Remember to unlock it: a locked grade is a usual reason for *I graded it and the gradebook didn't change*.

## Leave it out of the total

- **For everybody:** write **0** in its **Ponderaciones** box and save. This works when the category uses **Media ponderada de calificaciones** or **Natural**.
- **For one student:** in **Reporte del calificador**, with **Modo de edición** on, open the menu in their cell, edit the grade and tick **Excluídos**.
- **An activity that should never have a grade:** in its **Configuración** → **Calificación**, set the type to none. Do it before anybody has a grade.

## Mind this

A hidden grade can still count in the total. Check how the total looks for a student in **Reporte de usuario**.

## In MUS+AI

Ask the Course Assistant to say that an activity doesn't count. That changes MUS+AI's grades only, not Moodle's.

Moodle's own guide: [Grade hiding](https://docs.moodle.org/503/en/Grade_hiding) · [Grade items](https://docs.moodle.org/503/en/Grade_items) · [Quiz settings](https://docs.moodle.org/405/en/Quiz_settings)
