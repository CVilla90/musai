# Publish and verify approved grades and replies

## Prepare a record for this run

Bind each row to the professor, Moodle host, course, forum activity, discussion, starter post, active student, and the corresponding MUSAI activity. Include the reviewed access, duration and speech evidence, criterion points, previously recorded grade where applicable, proposed score, reply text, and requested action. For an edit, keep the exact existing reply ID and expected text. For a zero without a topic, the record only needs the student and activity grading action. Keep the record private and separate from reusable code and docs.

Re-read the live roster, topic, relevant link and existing reply before sending or saving. A repaired link, a new submission, a changed grade, or a different existing reply calls for recalculation or verification of the affected entry. Reuse a verified matching reply on reruns. Keep existing higher grades protected when the professor imposed a no-decrease rule. The saved grade and reply must show the same approved score if both are in scope.

## Moodle replies

- Use the professor's authenticated session and Moodle's native reply or edit flow. Check the course, discussion, parent post, and current account. For an edit, check the specific reply and its current content again. Existing correct access feedback can be edited to add a pending status rather than duplicated.
- Use the requested audience and confirm the intended visibility for a reply containing a score. Post just the approved reply text. Grades saved in the MUSAI activity column do not themselves create Moodle forum posts or write the Moodle gradebook.
- Keep each confirmed post ID and outcome. If a request returns an ambiguous result, re-open the exact discussion and look for the same professor-authored reply before retrying. After successful updates, use a fresh authenticated read to verify the text and score in the expected discussion. Record any unresolved failures separately.

## MUSAI activity scores

- Resolve the logged-in professor's owned course and the forum's Moodle course-module ID. Match the existing forum `Activity` by that identity. A gradebook export may also contain a similarly named unmapped row, so the activity title alone is insufficient. Verify the intended partial, category and weight against the professor's rubric. Apply only the necessary forum mapping when authorized to put the score in that grade matrix.
- The Grades matrix shows activity scores and can preview edits. Its browser inputs are temporary. For an authorized local save, use an available supported persistence path. In a local deployment without a forum save route, the repository model is `musai.models.Grade`, keyed by `student_id` and `activity_id` in this workflow. Verify the database and course ownership and compare the current grade to the reviewed value inside a scoped, backed-up transaction. Verify a unique existing row or insert and write only the intended activity. Mark the source and distinguish a local score from a verified Moodle gradebook save.
- Preserve previously approved scores unless explicitly superseded within the requested grading policy. Keep a genuine 0 as numeric zero and a student outside the active grading roster outside the batch. Record a provisional zero as pending in the grading notes. Whether zero or pending, use the approved distinction in the summary.
- Check the professor-facing **Grades → Grade matrix** from a fresh read. The activity column should match the planned roster, scores and any exclusions. A forum contributes its configured weight. An incomplete partial can display a provisional preview until the other activities are present. Leave persisted partial totals, unrelated activity grades, Moodle gradebook scores and SEGA untouched unless separately requested.

## Finish the handoff

Reconcile attempted and verified results by group. Give the professor the requested score and reply summary with confirmed reply links, and make clear which topics still need access or evidence. Remove temporary student media and transcripts when no longer needed. Retain only the authorized private audit and grading evidence.
