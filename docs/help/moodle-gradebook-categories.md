---
id: moodle-gradebook-categories
title: Set up gradebook categories and weights in Moodle
summary: Group activities by category in Moodle's gradebook and give each one its percentage. MUS+AI keeps its own weights apart.
applies_to: virtual3, aulas1, capacitacion
keywords: moodle, gradebook, categories, weights, percentage, libro de calificaciones, categorías, ponderación, ponderaciones, porcentaje, media ponderada
---

## Where

In the course choose **Calificaciones**, open the menu at the top left and choose **Configuración del Libro de Calificaciones**.

## Steps

1. Press **Añadir** → **Añadir categoría**. Name it, for example *Parcial 1* or *Exams*, and save.
2. Put each activity in its category. The easiest way is in the activity itself: **Configuración** → **Calificación** → **Categoría de calificación**.
3. Choose how the course adds up. On the course's row, open the menu under **Acciones**, press **Editar categoría** and set **Cálculo total (agregación)** to **Media ponderada de calificaciones**.
4. Write each category's percentage in the **Ponderaciones** column as a plain number, such as 30, 30 and 40, and press **Guardar cambios**.

## Mind this

- **Natural** is Moodle's default: it adds points, so an activity over 100 weighs ten times one over 10. Use **Media ponderada de calificaciones** when you think in percentages.
- **Excluir calificaciones vacías** changes the total a lot. Ticked, work without a grade doesn't count yet, and the student sees the average so far. Unticked, it counts as zero.
  When a period is over, ask the Course Assistant: **count missing work as 0 in Moodle for Partial 1**. It unticks this in that
  period's categories only, after you approve, and can put it back. It needs a category for the period in Moodle's gradebook.
- Changing this in the middle of the term changes every total at once. Export the grades first; see `moodle-export-grades`.

## In MUS+AI

MUS+AI computes your periods with **its own** categories and weights, and that is what goes to SEGA. Changing Moodle's gradebook doesn't change them. To change them, ask the Course Assistant what each category should be worth.

Moodle's own guide: [Grade categories](https://docs.moodle.org/503/en/Grade_categories) · [Grade settings](https://docs.moodle.org/405/en/Grade_settings)
