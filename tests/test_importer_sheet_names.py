"""A Moodle export named in English ("Grades") is still found (task 08, December 13, 2026)."""

import pandas as pd

from musai.grading import importer


def test_the_sheet_is_found_under_its_english_name(tmp_path):
    path = tmp_path / "grades.ods"
    with pd.ExcelWriter(path, engine="odf") as writer:
        pd.DataFrame([["Nombre", "Apellido(s)", "Número de ID"]]).to_excel(writer, sheet_name="Grades",
                                                                          header=False, index=False)
    raw = importer._read_sheet(path, "Calificaciones", engine="odf")
    assert list(raw.iloc[0]) == ["Nombre", "Apellido(s)", "Número de ID"]
