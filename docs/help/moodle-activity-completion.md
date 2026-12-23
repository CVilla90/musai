---
id: moodle-activity-completion
title: Mark activities as done and see everybody's progress
summary: Turn on completion in Moodle, choose what counts as done in each activity, and read the progress table.
applies_to: virtual3, aulas1, capacitacion
keywords: moodle, completion, progress, done, checkmark, track, finalización, completado, avance, progreso, palomita, marcar como hecho, condiciones de finalización
---

## Turn it on in the course

In the course choose **Configuración** → **Seguimiento de finalización**, and set it to **Sí**.

## Choose what counts as done

In the activity's **Configuración** open **Condiciones de finalización**:

- **Ninguno**: no mark.
- **Los estudiantes deben marcar manualmente la actividad como completada**: they press a button.
- **Añadir requisitos**: Moodle marks it when they meet them. Depending on the activity: see it, hand it in, post, get a grade, get a passing grade.

If you tick several requirements, students must meet **all** of them.

## See the progress

**Reportes** → **Finalización de actividad** shows a table with students and activities. You can download it.

## Mind this

- When students already have marks, the settings are locked. **Desbloquear opciones de finalización** lets you change them, and Moodle works out the marks again. Marks the students gave themselves can be lost.
- **Calificación aprobatoria** must be set in the activity if you use the passing grade as a requirement.
- This tracks progress. It doesn't change any grade.
- To open one activity after another, combine it with `moodle-restrict-access`.

Moodle's own guide: [Using activity completion](https://docs.moodle.org/405/en/Using_Activity_completion)
