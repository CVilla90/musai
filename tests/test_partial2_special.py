import io
import zipfile

import pytest

from musai.grading.activity_grader import InventoryRefused
from musai.grading.activity_submission import _sniff_artifact_type
from types import SimpleNamespace
from musai.grading.partial2_special import DOCX_MIME, docx_evidence, SpecialEvidence, score
from musai.grading.partial2_special import render_pdf_evidence
from musai.grading.partial2_workflow import check_roster, preflight


def word_file(*, media_name='word/media/image1.png', text='Student work'):
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w') as document:
        document.writestr('[Content_Types].xml', '<Types/>')
        document.writestr('word/document.xml',
                          '<document xmlns:w="test"><w:t>' + text + '</w:t></document>')
        document.writestr(media_name, b'\x89PNG\r\n\x1a\nexample')
    return output.getvalue()


def test_word_evidence_keeps_images_and_text_without_extracting_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    raw = word_file()
    assert _sniff_artifact_type(raw) == DOCX_MIME
    images, text = docx_evidence(raw)
    assert images == [(b'\x89PNG\r\n\x1a\nexample', 'image/png')]
    assert text == 'Student work'
    assert list(tmp_path.iterdir()) == []


def test_arbitrary_zip_is_not_accepted_as_word():
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w') as archive:
        archive.writestr('../image.png', b'not a Word file')
    assert _sniff_artifact_type(output.getvalue()) == ''


def test_pdf_render_preserves_all_pages_and_bounds_large_scan_dimensions():
    pymupdf = pytest.importorskip('pymupdf')
    document = pymupdf.open()
    document.new_page(width=3000, height=4000).insert_text((100, 100), 'Name in scanned evidence')
    images = render_pdf_evidence(document.tobytes())
    assert len(images) == 1 and images[0].startswith(b'\x89PNG')
    pixmap = pymupdf.Pixmap(images[0])
    assert max(pixmap.width, pixmap.height) <= 1800
    for _ in range(12):
        document.new_page()
    with pytest.raises(ValueError, match='12'):
        render_pdf_evidence(document.tobytes())


def test_preparation_requires_exact_matricula_set_and_no_duplicate_rows():
    check_roster([{'email': 'a12345@uach.mx'}], {'12345'})
    for rows in ([{'email': 'a12346@uach.mx'}],
                 [{'email': 'a12345@uach.mx'}, {'email': 'a12345@uach.mx'}],
                 [{'email': 'teacher@uach.mx'}]):
        with pytest.raises(InventoryRefused):
            check_roster(rows, {'12345'})


def evidence(**changes):
    values = dict(correct_task=True, name_visible=True, name_matches=True,
                  date_visible=True, readable=True, completion_level=4,
                  mural_present=True, mural_matches_monologue=True, evidence='Visible work')
    values.update(changes)
    return SpecialEvidence(**values)


def test_typing_submission_and_added_name_are_the_only_score_inputs():
    assert score(evidence(correct_task=False, completion_level=0, date_visible=False,
                          valid_typingbee_result=False, visible_name_text='Edited name'),
                 task='typing')['proposed_grade'] == 100
    no_name = score(evidence(name_visible=False, name_matches=False), task='typing')
    assert no_name['proposed_grade'] == 80
    assert 'falta el nombre' in no_name['proposed_feedback']
    assert not no_name['needs_human_review']
    guest = score(evidence(visible_name_text='Guest#2', name_matches=False), task='typing')
    assert guest['proposed_grade'] == 80 and not guest['needs_human_review']


@pytest.mark.parametrize('task,missing_identity_grade', [('routine', 90), ('resume', 90), ('mural', 95)])
def test_workbooks_preserve_level_specific_identity_deductions(task, missing_identity_grade):
    assert score(evidence(), task=task)['proposed_grade'] == 100
    assert score(evidence(name_visible=False, name_matches=False, date_visible=False),
                 task=task)['proposed_grade'] == missing_identity_grade
    wrong = score(evidence(correct_task=False), task=task)
    assert wrong['proposed_grade'] == 0 and wrong['needs_human_review']


def test_missing_mural_retains_the_written_deliverable_and_identity_points():
    assert score(evidence(mural_present=False), task='mural')['proposed_grade'] == 55


def test_mixed_batch_preflight_refuses_changed_submission_comment_and_wrong_course():
    course, activity = SimpleNamespace(id=1), SimpleNamespace(id=2, moodle_cmid=3, max_points=100)
    row = dict(moodle_user_id='4', full_name='Student', email='a12345@uach.mx', status='missing',
               submitted_at='', file_names=[], current_grade='', current_comment='')
    plan = dict(mode='missing_dryrun', course_id=1, activity_id=2, moodle_cmid=3,
                moodle_user_id='4', maximum_points=100, proposed_grade='0', proposed_feedback='No work')
    preflight([plan], original_rows=[row], fresh_rows=[row], course=course, activity=activity)
    for changes in ({'status': 'submitted'}, {'current_comment': 'Teacher feedback'},
                    {'current_grade': '75'}, {'email': 'a99999@uach.mx'}):
        with pytest.raises(InventoryRefused):
            preflight([plan], original_rows=[row], fresh_rows=[dict(row, **changes)],
                      course=course, activity=activity)
    with pytest.raises(InventoryRefused):
        preflight([dict(plan, course_id=9)], original_rows=[row], fresh_rows=[row],
                  course=course, activity=activity)
