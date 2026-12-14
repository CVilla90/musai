"""Filtered Excel gradebooks and course-bound, reviewable updates."""

import hmac
import json
from datetime import datetime, timezone
from io import BytesIO
from zipfile import BadZipFile, ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException

from musai.config import settings
from musai.grading import weights
from musai.grading.gradebook_changes import InvalidChange, course_data, number
from musai.models import GradebookItem, Semester
from musai.moodle_spaces import course_host
from musai.sega_periods import normalized

MAX_FILE = 8 * 1024 * 1024
MAX_ROWS = 1050
MAX_COLS = 1024
INPUT_HEADER = 10
FIRST = INPUT_HEADER + 1
MARK_LABELS = {4: "Grading period", 5: "Category", 6: "Activity weight (%)", 7: "Bonus points (maximum)",
               9: "Effective weight (%)"}
COLORS = {
    "": ("E2E8F0", "F8FAFC", "EEF2F7"),
    "1": ("CFE0FA", "F1F6FD", "E4EFFD"), "2": ("CBEBDD", "EFF9F3", "E2F4E9"),
    "3": ("F9E1BB", "FFF8EB", "FCF0D8"), "4": ("E5DAFB", "F8F4FE", "EEE6FC"),
    "5": ("F7D6E4", "FEF4F8", "FAE6EF"), "final": ("C4DDDF", "E7F2F3", "D8EAEC"),
}
TOTAL_COLORS = {
    "1": ("E0ECFC", "D6E5FA"), "2": ("DDF1E6", "D2ECDF"), "3": ("FBEDD5", "F8E5C6"),
    "4": ("EFE6FC", "E8DDFC"), "5": ("FCE6EF", "F8DCE9"), "final": ("D5E9EB", "CBE3E5"),
}


def _put(sheet, row, col, value):
    cell = sheet.cell(row, col, value)
    if isinstance(value, str):
        cell.data_type = "s"
    return cell


def _signature(body):
    return hmac.digest(settings.session_secret.encode(), b"gradebook-xlsx-v1:" + body.encode(), "sha256").hex()


def _format(cell, tone="", *, header=False, total=False):
    index = cell.row % 2
    color = (COLORS[tone][0] if header else TOTAL_COLORS[tone][index]
             if total and tone else COLORS[tone][1 + index])
    cell.fill = PatternFill("solid", fgColor=color)
    cell.font = Font(name="Calibri", size=11, color="162743", bold=header or total)
    if header:
        cell.alignment = Alignment(vertical="center", wrap_text=True)


def _period_formula(period, index, end):
    scores = f"INDEX(Marks!$C:${end},ROW(),0)"
    selector = f"(Marks!$C$4:${end}$4=Weights!$G${index})*(Marks!$C$10:${end}$10<>\"\")"
    share = f"Marks!$C$9:${end}$9"
    bonus = f"Marks!$C$7:${end}$7"
    weighted = f"SUMPRODUCT({selector},{scores},{share})/1000"
    earned = f"SUMPRODUCT({selector},{scores},{bonus})/100"
    marked = f"SUMPRODUCT({selector},--ISNUMBER({scores}),--({share}>0))"
    if period["special"]:
        required = f"SUMPRODUCT({selector},--({share}>0))"
        present = f"SUMPRODUCT({selector},--({share}>0),--ISNUMBER({scores}))"
        roster = f'COUNTIFS(Adjustments!$A:$A,$B11,Adjustments!$B:$B,Weights!$G${index},Adjustments!$F:$F,1)'
        # Relative row in the roster reference is replaced on each copied formula.
        return f'IF(OR({required}=0,{required}<>{present},{roster}=0),"",ROUND(MIN(10,{weighted}+{earned}),1))'
    exact = f"ROUND(MAX(0.1,MIN(10,{weighted})),1)"
    filters = f"Adjustments!$A:$A,$B11,Adjustments!$B:$B,Weights!$G${index}"
    mode = f"SUMIFS(Adjustments!$C:$C,{filters})"
    manual = f"SUMIFS(Adjustments!$D:$D,{filters})"
    extra = f"SUMIFS(Adjustments!$E:$E,{filters})"
    adjusted = f"IF({mode}=1,ROUND(SQRT({exact}/10)*10,1),IF({mode}=2,{manual},{exact}))"
    return f'IF({marked}=0,"",ROUND(MAX(0,MIN(10,{adjusted}+{extra}+{earned})),1))'


def export(sess, course, sheet, filters, tr):
    book = Workbook()
    page = book.active
    page.title = "Gradebook"
    marks = book.create_sheet("Marks")
    config = book.create_sheet("Weights")
    adjustments = book.create_sheet("Adjustments")
    adjustments.sheet_state = "hidden"
    meta = book.create_sheet("_MUSAI")
    meta.sheet_state = "veryHidden"
    semester = sess.get(Semester, course.semester_id)
    shown = filters["filtered_rows"]
    setup = weights.settings_for(sess, course.id)
    labels = {key: label if key in setup.categories else tr(label) for key, label in weights.labels_for(setup).items()}
    activities, _, _ = course_data(sess, course)
    periods = {key: period for key, period in sheet["periods"].items() if period["partial"]}
    names = {key: period["name"] for key, period in periods.items()}
    for key, name in list(names.items()):
        if tuple(names.values()).count(name) > 1:
            names[key] = f"{name} ({periods[key]['partial'].id})"
    sources = [(key, col) for key, period in periods.items() for col in period["activities"]]
    if len(sources) + 26 > MAX_COLS or len(shown) + FIRST + 29 > MAX_ROWS or len(sources) * len(shown) > 90000:
        raise InvalidChange("Use a smaller student filter before downloading this workbook.")
    end = get_column_letter(len(sources) + 26)
    metadata = [
        (tr("MUS+AI Gradebook"), course.moodle_fullname or course.subject),
        (tr("Workspace"), course_host(course)), (tr("Group"), course.group_code),
        (tr("Subject"), course.subject), (tr("Semester"), semester.name if semester else ""),
        (tr("Course dates"), f"{semester.starts_on} – {semester.ends_on}" if semester else ""),
        (tr("Downloaded (UTC)"), datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")),
        (tr("View"), tr(sheet["view"].title()) if sheet["view"] not in periods else names[sheet["view"]]),
        (tr("Edit grades on the Marks sheet. Upload this workbook in Course Assistant to review your changes."), None),
    ]
    for row, (label, value) in enumerate(metadata, 1):
        _put(page, row, 1, label)
        _put(page, row, 2, value)
    page["A1"].font = Font(name="Calibri", size=15, bold=True, color="162743")
    page.row_dimensions[1].height = 23
    _put(marks, 1, 1, tr("Use the blank columns for new activities and the blank rows for new students."))
    _put(marks, 2, 1, tr("Enter marks from 0 to 100. Use period and category names from Weights."))
    for row, label in MARK_LABELS.items():
        _put(marks, row, 1, tr(label))
    for tab in (page, marks):
        _put(tab, INPUT_HEADER, 1, tr("Student"))
        _put(tab, INPUT_HEADER, 2, tr("Student ID"))
        tab.freeze_panes = f"C{FIRST}"
        tab.column_dimensions["A"].width = 36
        tab.column_dimensions["B"].width = 17
        tab.row_dimensions[INPUT_HEADER].height = 33
        for col in (1, 2):
            _format(tab.cell(INPUT_HEADER, col), header=True)
    marks.row_dimensions[3].hidden = marks.row_dimensions[8].hidden = True
    config.append([tr("Grading period"), tr("Category"), tr("Weight category"), tr("Category weight (%)")])
    config.freeze_panes = "A2"
    for col in "ABCD":
        config.column_dimensions[col].width = 29
    config.column_dimensions["E"].hidden = config.column_dimensions["G"].hidden = True
    adjustments.append(["Student ID", "Period", "Curve", "Manual", "Extra", "Registered"])
    period_index = {}
    config_row = 2
    for index, (key, period) in enumerate(periods.items(), 2):
        period_index[key] = index
        _put(config, index, 7, names[key])
        plan = weights.for_period(setup, period["partial"], [activities[c["id"]] for c in period["activities"]], sess)
        for cat in labels:
            bucket = plan.bucket(cat)
            for col, value in enumerate((names[key], labels[cat], labels[bucket],
                                         100 * plan.shares.get(bucket, 0), names[key] + "|" + labels[cat]), 1):
                _put(config, config_row, col, value)
            config_row += 1
    config_end = config.max_row
    for col in range(1, 5):
        _format(config.cell(1, col), header=True)

    sources_by_key = {}
    manifest = {"course": course.id, "professor": course.professor_id, "items": {}, "students": {},
                "periods": {name: periods[key]["partial"].id for key, name in names.items()}}
    manifest["categories"] = {label: key for key, label in labels.items()}
    for col, (key, activity) in enumerate(sources, 3):
        sources_by_key[activity["key"]] = get_column_letter(col)
        opt = sess.get(GradebookItem, activity["id"]) if activity["local"] else None
        spec = [activity["name"], names[key], labels[activity["category"]], opt.weight_pct if opt else None,
                opt.bonus_points if opt else None]
        manifest["items"][str(activity["id"])] = spec
        _put(marks, 3, col, activity["id"])
        for row, value in zip((10, 4, 5, 6, 7), spec):
            _put(marks, row, col, value)
        _format(marks.cell(INPUT_HEADER, col), periods[key]["tone"], header=True)
        marks.column_dimensions[get_column_letter(col)].width = 21
    for col in range(3, len(sources) + 27):
        letter = get_column_letter(col)
        period, cat, bucket = f"{letter}$4", f"{letter}$5", f"{letter}$8"
        marks[f"{letter}8"] = (f'=IFERROR(INDEX(Weights!$C$2:$C${config_end},'
                               f'MATCH({period}&"|"&{cat},Weights!$E$2:$E${config_end},0)),"")')
        same = f'($C$4:${end}$4={period})*($C$8:${end}$8={bucket})*($C$10:${end}$10<>"")'
        fixed = f"$C$6:${end}$6"
        bonuses = f"$C$7:${end}$7"
        # Match the category row, so aliases such as Forum → Exam do not add the share twice.
        share = (f'SUMIFS(Weights!$D$2:$D${config_end},Weights!$A$2:$A${config_end},{period},'
                 f'Weights!$B$2:$B${config_end},{cat})')
        marks[f"{letter}9"] = (f'=IF(OR({letter}$10="",{bucket}="",{letter}$7>0,{share}=0),0,'
                               f'IF(ISNUMBER({letter}$6),{letter}$6,MAX(0,{share}'
                               f'-SUMPRODUCT({same},{fixed}))/MAX(1,SUMPRODUCT('
                               f'{same},1-ISNUMBER({fixed}),--({bonuses}<=0)))))')
        marks[f"{letter}9"].number_format = "0.00"

    labels_by_key = {key: period["name"] if period["partial"] else tr(period["name"])
                     for key, period in sheet["periods"].items()}
    labels_by_key["course-final"] = tr("Course final grade")
    output = [(group["tone"], col) for group in sheet["groups"] for col in group["columns"]]
    totals = {key: get_column_letter(len(output) + index + 3) for index, key in enumerate(periods)}
    for col, (tone, column) in enumerate(output, 3):
        _put(page, INPUT_HEADER, col, column.get("name") or labels_by_key[column["key"]])
        _format(page.cell(INPUT_HEADER, col), tone, header=True, total=column["total"])
        page.column_dimensions[get_column_letter(col)].width = 23
    for letter in totals.values():
        page.column_dimensions[letter].hidden = True

    for row_index, row in enumerate(shown, FIRST):
        student = row["student"]
        _put(marks, row_index, 1, student.full_name)
        _put(marks, row_index, 2, student.matricula).number_format = "@"
        state = {}
        for col, (key, source) in enumerate(sources, 3):
            source_key = source["key"]
            if source_key not in row["editable"]:
                continue
            value = row["scores"].get(source_key)
            _put(marks, row_index, col, value)
            _format(marks.cell(row_index, col), periods[key]["tone"])
            state[str(source["id"])] = [value, row["revisions"].get(source_key)]
        manifest["students"][student.matricula] = state
        for key, period in periods.items():
            saved = row["adjustments"].get(key)
            if saved:
                manual = saved.curve_mode == "manual" and saved.final_value_0_10 is not None
                adjustments.append([None, None, 2 if manual else 1 if saved.curve_mode == "auto" else 0,
                                    saved.final_value_0_10, saved.extra_points, 0])
            elif period["special"] and key in row["scores"] and any(
                    activity["key"] in row["editable"] for activity in period["activities"]):
                adjustments.append([None, None, 0, None, 0, 1])
            else:
                continue
            _put(adjustments, adjustments.max_row, 1, student.matricula)
            _put(adjustments, adjustments.max_row, 2, names[key])

    ordinary = [key for key, period in periods.items() if not period["special"]][:3]
    for row_index in range(FIRST, FIRST + len(shown) + 30):
        for col, letter in ((1, "A"), (2, "B")):
            page.cell(row_index, col, f'=IF(INDEX(Marks!${letter}:${letter},ROW())="","",INDEX(Marks!${letter}:${letter},ROW()))')
            if row_index < FIRST + len(shown):
                _format(page.cell(row_index, col), total=(col == 1))
                _format(marks.cell(row_index, col), total=(col == 1))
            marks.cell(row_index, 2).number_format = "@"
        for key, letter in totals.items():
            formula = _period_formula(periods[key], period_index[key], end).replace("$B11,", f"$B{row_index},")
            page[f"{letter}{row_index}"] = "="+formula
        for col, (tone, column) in enumerate(output, 3):
            key = column["key"]
            formula = '=""'
            if key in sources_by_key:
                source = f"INDEX(Marks!${sources_by_key[key]}:${sources_by_key[key]},ROW())"
                formula = f'=IF(ISNUMBER({source}),{source},"")'
            elif key in totals:
                formula = f'={totals[key]}{row_index}'
            elif key == "course-final" and len(ordinary) == 3:
                refs = [f"{totals[period]}{row_index}" for period in ordinary]
                formula = (f'=IF(COUNT({",".join(refs)})=3,ROUND('
                           f'{refs[0]}*0.3+{refs[1]}*0.3+{refs[2]}*0.4,1),"")')
            cell = page.cell(row_index, col, formula)
            cell.number_format = "0.00" if column.get("activity") else "0.0"
            if row_index < FIRST + len(shown):
                _format(cell, tone, total=column["total"])
    if shown:
        page.auto_filter.ref = f"A{INPUT_HEADER}:{get_column_letter(len(output) + 2)}{FIRST + len(shown) - 1}"
        marks.auto_filter.ref = f"A{INPUT_HEADER}:{get_column_letter(len(sources) + 2)}{FIRST + len(shown) - 1}"
    payload = json.dumps(manifest, ensure_ascii=True, separators=(",", ":"))
    _put(meta, 1, 1, _signature(payload))
    for index, offset in enumerate(range(0, len(payload), 28000), 2):
        _put(meta, index, 1, payload[offset:offset+28000])
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def _editable(cell):
    if cell.data_type in {"f", "e"}:
        raise InvalidChange("Use plain values for activity details and marks on the Marks sheet.")
    return cell.value


def _read(data):
    try:
        with ZipFile(BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > 60 or sum(member.file_size for member in members) > 36 * 1024 * 1024:
                raise InvalidChange("This workbook is too large.")
        return load_workbook(BytesIO(data), read_only=True, keep_links=False)
    except InvalidChange:
        raise
    except (BadZipFile, InvalidFileException, KeyError, ValueError, OSError, SyntaxError, RuntimeError):
        raise InvalidChange("Choose a Gradebook Excel workbook downloaded from MUS+AI.") from None


def changes(data, course):
    book = _read(data)
    try:
        if "_MUSAI" not in book or "Marks" not in book:
            raise InvalidChange("Choose a Gradebook Excel workbook downloaded from MUS+AI.")
        manifest_rows = book["_MUSAI"].iter_rows(max_row=100, max_col=1, values_only=True)
        signature, = next(manifest_rows)
        payload = "".join(str(row[0]) for row in manifest_rows if row[0] is not None)
        if not isinstance(signature, str) or not hmac.compare_digest(_signature(payload), signature):
            raise InvalidChange("This workbook is missing its original Gradebook information.")
        manifest = json.loads(payload)
        if (manifest["course"], manifest["professor"]) != (course.id, course.professor_id):
            raise InvalidChange("This workbook belongs to a different course.")
        sheet = book["Marks"]
        if not sheet.max_row or not sheet.max_column or sheet.max_row > MAX_ROWS or sheet.max_column > MAX_COLS:
            raise InvalidChange("This workbook is too large.")
        rows = sheet.iter_rows()
        headers = [next(rows) for _ in range(INPUT_HEADER)]
        items, marks, students, columns = [], [], [], []
        seen = set()
        for index in range(2, sheet.max_column):
            spec = [_editable(headers[row - 1][index]) for row in (10, 4, 5, 6, 7)]
            ref = _editable(headers[2][index])
            if ref is None and all(value is None for value in spec):
                continue
            if ref is not None and (type(ref) is not int or str(ref) not in manifest["items"] or ref in seen):
                raise InvalidChange("An activity column has an invalid or duplicate ID.")
            current = manifest["items"].get(str(ref))
            ref = ref if ref is not None else f"new-{index}"
            seen.add(ref)
            if current != spec:
                if not spec[0] or spec[1] not in manifest["periods"] or spec[2] not in manifest["categories"]:
                    raise InvalidChange("Enter an activity name, grading period and category from Weights.")
                expected = [current[0], manifest["periods"][current[1]], manifest["categories"][current[2]],
                            current[3], current[4]] if current else None
                items.append({"ref": ref, "name": spec[0], "period": manifest["periods"][spec[1]],
                              "category": manifest["categories"][spec[2]], "weight": spec[3], "bonus": spec[4],
                              "expected_item": expected})
            columns.append((index, ref))
        seen.clear()
        for row in rows:
            name, mat = _editable(row[0]), _editable(row[1])
            active = [(ref, _editable(row[index])) for index, ref in columns]
            if mat is None and name is None and all(value is None for _, value in active):
                continue
            mat = str(mat).strip() if mat is not None else ""
            if not mat or mat in seen:
                raise InvalidChange("Enter one student ID per row.")
            seen.add(mat)
            baseline = manifest["students"].get(mat)
            if baseline is None:
                students.append({"matricula": mat, "name": name})
            for ref, raw in active:
                previous = baseline.get(str(ref), [None, None]) if baseline is not None else [None, None]
                value = number(raw)
                if value == previous[0]:
                    continue
                marks.append({"matricula": mat, "activity": ref, "value": value, "expected": previous})
        return {"items": items, "marks": marks, "students": students}
    finally:
        book.close()
