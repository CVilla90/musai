---
id: moodle-restrict-access
title: Open an activity only on a date, after a grade or for one group
summary: Moodle's Restringir acceso: conditions a student must meet before entering an activity.
applies_to: virtual3, aulas1, capacitacion
keywords: moodle, restrict access, condition, date, grade, group, unlock, restringir acceso, condición, fecha, calificación, grupo, bloquear, requisito
---

1. Turn on **Modo de edición**, open the activity's three-dot menu and choose **Editar ajustes**.
2. Open **Restringir acceso** and press **Añadir restricción...**
3. Choose the condition:
   - **Fecha**: from or until a day and time.
   - **Calificación**: a minimum or maximum in another activity.
   - **Grupo**: only appears when the course has groups.
   - **Finalización de actividad**: after they complete another one. Only appears when completion is on; see `moodle-activity-completion`.
   - **Perfil del usuario**: by a detail in their profile.
4. Save.

## The eye beside each condition

- **Open eye:** students see the activity in grey, with the reason. Good for *this opens on Monday*.
- **Closed eye:** students who don't meet the condition don't see it at all.

## Several conditions

At the top you choose whether students must meet **all** of them or **any** of them. **Conjunto de restricciones** puts some together, for example *(group A and Monday) or (group B and Tuesday)*.

## Mind this

- This is different from the activity's own dates. If a student can't enter and the dates look right, look here.
- An extension or an override doesn't skip a restriction.
- A tab can have restrictions too, and they apply to everything inside it.

Moodle's own guide: [Restrict access settings](https://docs.moodle.org/405/en/Restrict_access_settings) · [Using restrict access](https://docs.moodle.org/405/en/Using_restrict_access)
