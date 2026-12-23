---
id: moodle-backup-import-reset
title: Back up, restore, import or reset a course
summary: The four tools in Moodle's Reutilización de curso, what each one changes, and what to save before the end of the term.
applies_to: virtual3, aulas1, capacitacion
keywords: moodle, backup, restore, import, reset, end of semester, copy course, respaldo, copia, restaurar, importar, reiniciar, fin de semestre, vaciar curso
---

They are all in the course: **Más** → **Reutilización de curso**, then the menu at the top left.

| Tool | What it does | Danger |
|---|---|---|
| **Copia de respaldo** | Makes one file (.mbz) with the course | None |
| **Importar** | Copies activities from another course of yours into this one | Low: it only adds |
| **Restaurar** | Puts a backup file into a course | High if you choose to delete first |
| **Reiniciar** | Removes students' work and grades, keeps the activities | **High: it can't be undone** |

## Back up

Choose **Copia de respaldo** and press **Saltar al paso final** if you want everything. When it finishes, download the file and keep it somewhere of your own.

## Import from another course

Choose **Importar**, pick the course, then tick what you want. It never brings students or grades. If you do it twice you get everything twice.

## Restore

Add the file and choose carefully: **Fusionar el curso del respaldo con este curso** adds to what is there. **Eliminar los contenidos de este curso y después restaurar** deletes the course's activities first, with the students' work.

## Reset for a new group

1. Make a backup and export the grades first. See `moodle-export-grades`.
2. Choose **Reiniciar**. **Seleccionar por defecto** ticks the usual options; read them one by one.
3. A new **Fecha de inicio del curso** moves the dates of the activities by the same number of days.
4. Press **Reiniciar curso**.

Do it only when the grades are already in SEGA and nobody can ask for a review. If your faculty gives you a new empty course each term, you don't need it: use **Importar** in the new one.

## In MUS+AI

Ask the Course Assistant to back up the course, or to restore a backup. It offers a safety backup before it replaces anything. MUS+AI doesn't reset courses. See `tab-transfer` and `copy-a-course-faster`.

Moodle's own guide: [Course backup](https://docs.moodle.org/405/en/Course_backup) · [Course restore](https://docs.moodle.org/503/en/Course_restore) · [Reset course](https://docs.moodle.org/405/en/Reset_course)
