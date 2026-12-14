from musai.grading.activity_vision import (
    WorkbookEvidence,
    WorkbookPage10Evidence,
    WorkbookPages6061Evidence,
    score_evidence,
    score_page_10_evidence,
    score_pages_60_61_evidence,
    apply_review_policy,
)


def _evidence(**overrides):
    base = dict(
        correct_page_12=True,
        whole_page_visible=True,
        page_readable=True,
        student_name_visible=True,
        student_name_matches_expected=True,
        date_visible=True,
        vocabulary_lines_1_to_4=["challenges", "skills", "mental health", "adaptability"],
        academic_words_1_to_5=[
            "access", "awareness", "collaboratively", "expectations", "participate"
        ],
        reading_choices_1_to_4=["c", "b", "b", "a"],
        uncertain_fields=[],
        observation="",
    )
    return WorkbookEvidence(**{**base, **overrides})


def test_the_answer_key_and_rubric_produce_100():
    result = score_evidence(_evidence(), expected_name="Student One")
    assert result["proposed_grade"] == 100
    assert result["proposed_feedback"] == "100/100: todo correcto y la foto es legible."
    assert sum(row["points_awarded"] for row in result["criteria"]) == 100
    assert result["needs_human_review"] is False


def test_points_are_computed_from_transcription_instead_of_model_arithmetic():
    result = score_evidence(_evidence(
        vocabulary_lines_1_to_4=["challenges", "", "mental health", "adaptability"],
        academic_words_1_to_5=[
            "access", "awareness", "expectations", "collaboratively", "participate"
        ],
        reading_choices_1_to_4=["c", "a", "b", "a"],
        whole_page_visible=False,
    ), expected_name="Student One")
    assert result["proposed_grade"] == 66.25
    assert "3/4 vocabulario" in result["proposed_feedback"]
    assert "3/5 orden" in result["proposed_feedback"]
    assert "3/4 lectura" in result["proposed_feedback"]
    assert "foto incompleta" in result["proposed_feedback"]


def test_wrong_physical_page_is_the_only_zero_gate():
    result = score_evidence(_evidence(
        correct_page_12=False,
    ), expected_name="Student One")
    assert result["proposed_grade"] == 0
    assert all(row["points_awarded"] == 0 for row in result["criteria"])
    assert "no es la página 12" in result["proposed_feedback"]


def test_exception_review_policy_routes_hard_zero_to_a_person_without_changing_it():
    scored = score_evidence(
        _evidence(correct_page_12=False), expected_name="Student One")
    result = apply_review_policy(scored, "exceptions")
    assert result["proposed_grade"] == 0
    assert result["needs_human_review"] is True
    assert result["review_reasons"] == ["hard-zero page gate"]


def test_uncertain_review_policy_does_not_make_missing_date_ceremonial_review_work():
    scored = score_evidence(
        _evidence(date_visible=False), expected_name="Student One")
    result = apply_review_policy(scored, "exceptions")
    assert result["proposed_grade"] == 95
    assert result["needs_human_review"] is False


def test_missing_name_and_date_deduct_five_points_each_without_erasing_work():
    result = score_evidence(_evidence(
        student_name_visible=False,
        student_name_matches_expected=False,
        date_visible=False,
    ), expected_name="Student One")
    assert result["proposed_grade"] == 90
    assert result["gate_reasons"] == []
    assert result["deduction_reasons"] == ["falta el nombre", "falta la fecha"]
    assert "falta el nombre" in result["proposed_feedback"]
    assert "falta la fecha" in result["proposed_feedback"]


def test_visual_uncertainty_forces_human_review():
    result = score_evidence(
        _evidence(uncertain_fields=["reading choice 3"]), expected_name="Student One")
    assert result["needs_human_review"] is True
    assert result["review_reasons"] == ["reading choice 3"]


def _page_10_evidence(**overrides):
    base = dict(
        correct_page_10=True,
        whole_page_visible=True,
        page_readable=True,
        student_name_visible=True,
        student_name_matches_expected=True,
        date_visible=True,
        smartphone_features_circled=True,
        agree_disagree_marks_1_to_5=[
            "agree", "disagree", "agree", "agree", "disagree"
        ],
        smartphone_type="Android",
        app_names_1_to_4=["WhatsApp", "Maps", "Spotify", "Calendar"],
        app_uses_1_to_4=["talk", "navigate", "listen", "organize"],
        uncertain_fields=[],
        observation="",
    )
    return WorkbookPage10Evidence(**{**base, **overrides})


def test_page_10_complete_personal_answers_produce_100_without_an_answer_key():
    result = score_page_10_evidence(_page_10_evidence(), expected_name="Student One")
    assert result["proposed_grade"] == 100
    assert result["proposed_feedback"] == "100/100: todo completo y la foto es legible."


def test_page_10_scores_only_visible_completed_rows_and_identity_deductions():
    result = score_page_10_evidence(_page_10_evidence(
        agree_disagree_marks_1_to_5=["agree", "", "disagree", "", "agree"],
        app_uses_1_to_4=["talk", "", "listen", ""],
        date_visible=False,
    ), expected_name="Student One")
    assert result["proposed_grade"] == 67.5
    assert "3/5 opiniones" in result["proposed_feedback"]
    assert "2/4 apps" in result["proposed_feedback"]
    assert "falta la fecha" in result["proposed_feedback"]


def test_page_10_wrong_physical_book_page_is_the_only_zero_gate():
    result = score_page_10_evidence(
        _page_10_evidence(correct_page_10=False), expected_name="Student One")
    assert result["proposed_grade"] == 0
    assert all(row["points_awarded"] == 0 for row in result["criteria"])


def test_page_10_missing_name_and_date_deduct_only_ten_points():
    result = score_page_10_evidence(_page_10_evidence(
        student_name_visible=False,
        student_name_matches_expected=False,
        date_visible=False,
    ), expected_name="Student One")
    assert result["proposed_grade"] == 90


def _pages_60_61_evidence(**overrides):
    base = dict(
        correct_sparkling_3_pages_60_and_61=True,
        page_60_whole_visible=True,
        page_61_whole_visible=True,
        page_60_readable=True,
        page_61_readable=True,
        student_name_visible=True,
        student_name_matches_expected=True,
        date_visible=True,
        past_participles_correct_count=21,
        present_perfect_forms_correct_count=12,
        correct_form_choices_correct_count=10,
        since_for_items_correct_count=10,
        research_answers_complete_count=10,
        uncertain_fields=[],
        observation="",
    )
    return WorkbookPages6061Evidence(**{**base, **overrides})


def test_pages_60_61_complete_work_produces_100():
    result = score_pages_60_61_evidence(
        _pages_60_61_evidence(), expected_name="Student One")
    assert result["proposed_grade"] == 100
    assert result["proposed_feedback"] == (
        "100/100: todo completo y las dos fotos son legibles.")


def test_pages_60_61_scores_each_live_rubric_bucket_proportionally():
    result = score_pages_60_61_evidence(_pages_60_61_evidence(
        past_participles_correct_count=14,
        present_perfect_forms_correct_count=6,
        correct_form_choices_correct_count=8,
        since_for_items_correct_count=9,
        research_answers_complete_count=8,
        date_visible=False,
        page_61_readable=False,
    ), expected_name="Student One")
    assert result["proposed_grade"] == 70.5
    assert "14/21 participios" in result["proposed_feedback"]
    assert "falta la fecha" in result["proposed_feedback"]
    assert "1/2 fotos" in result["proposed_feedback"]


def test_pages_60_61_wrong_or_incomplete_physical_spread_is_zero_gate():
    result = score_pages_60_61_evidence(_pages_60_61_evidence(
        correct_sparkling_3_pages_60_and_61=False,
        page_61_whole_visible=False,
    ), expected_name="Student One")
    assert result["proposed_grade"] == 0
    assert all(row["points_awarded"] == 0 for row in result["criteria"])


def test_pages_60_61_missing_name_and_date_deduct_only_five_points():
    result = score_pages_60_61_evidence(_pages_60_61_evidence(
        student_name_visible=False,
        student_name_matches_expected=False,
        date_visible=False,
    ), expected_name="Student One")
    assert result["proposed_grade"] == 95
