from musai.automation.sega import _complete_roster_diff, _snapshot


class _Page:
    def __init__(self, rows):
        self.rows = rows

    def evaluate(self, _script):
        return self.rows


def test_an_open_blank_dropdown_does_not_parse_its_option_list_as_grade_ten():
    page = _Page([{
        "matricula": "409902",
        "has_select": True,
        "sel_value": "Seleccionar una opción",
        "row_text": "409902 STUDENT Seleccionar una opción 0.1 0.2 9.9 10",
    }])

    assert _snapshot(page)["409902"]["grade"] is None
    assert _snapshot(page)["409902"]["source"] == "select_blank"


def test_a_selected_open_grade_is_read_from_the_selected_option():
    page = _Page([{
        "matricula": "409902", "has_select": True, "sel_value": "8.6",
        "row_text": "409902 STUDENT 0.1 0.2 8.6 10",
    }])

    assert _snapshot(page)["409902"]["grade"] == 8.6
    assert _snapshot(page)["409902"]["source"] == "select"


def test_a_locked_grade_is_read_from_row_text_when_there_is_no_dropdown():
    page = _Page([{
        "matricula": "409902", "has_select": False, "sel_value": "",
        "row_text": "409902 STUDENT 7.9 0",
    }])

    assert _snapshot(page)["409902"]["grade"] == 7.9
    assert _snapshot(page)["409902"]["source"] == "text"


def test_a_complete_roster_of_blank_sega_cells_is_a_successful_dry_run():
    assert _complete_roster_diff({
        "total": 30, "matches": 0, "differs": 0, "blank": 30,
        "missing_in_sega": 0, "extra_in_sega": 0, "unreadable": 0,
    })


def test_a_moodle_only_student_is_treated_as_deactivated_when_active_rows_are_safe():
    base = {
        "total": 30, "matches": 0, "differs": 0, "blank": 29,
        "missing_in_sega": 1, "extra_in_sega": 0, "unreadable": 0,
    }
    assert _complete_roster_diff(base)


def test_an_unreadable_or_empty_sega_table_does_not_mark_the_dashboard_checked():
    base = {
        "total": 30, "matches": 0, "differs": 0, "blank": 29,
        "missing_in_sega": 1, "extra_in_sega": 0, "unreadable": 0,
    }
    assert not _complete_roster_diff({**base, "blank": 29, "missing_in_sega": 0,
                                      "unreadable": 1})
    assert not _complete_roster_diff({
        **base, "blank": 0, "missing_in_sega": 30,
    })


def test_an_extra_sega_student_remains_a_hard_roster_failure():
    assert not _complete_roster_diff({
        "total": 30, "matches": 0, "differs": 0, "blank": 29,
        "missing_in_sega": 1, "extra_in_sega": 1, "unreadable": 0,
    })
