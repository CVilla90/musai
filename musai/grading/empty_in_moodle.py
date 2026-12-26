"""Moodle's own switch for work nobody handed in: "Exclude empty grades", in each category of a course's gradebook.

On, as Moodle leaves it, an empty mark is left out, so a student with one task done can see a 10. Off, it counts as 0, in
quizzes, forums and homework alike. No mark is written on anyone: late work is graded as always, and the switch goes back.
Moodle keeps it per category, so it serves one grading period only when the gradebook has a category for that period.
Measured on December 25, 2026 in both Moodle versions of the university (`/grade/edit/tree`).
"""

from __future__ import annotations

from musai.automation.moodle_direct import MoodleSourceError
from musai.coursebuild.content_moodle import all_values, require

TREE, FORM = "/grade/edit/tree/index.php", "/grade/edit/tree/category.php"
SWITCH = "aggregateonlygraded"

FIXED = "The university fixed this setting in Moodle, so it can't be changed here."
CHANGED = "The gradebook changed in Moodle since this proposal. Ask the Course Assistant again."
UNVERIFIED = "Moodle did not confirm the change. Check it in Moodle's gradebook setup."
UNREAD = "Moodle did not show this course's gradebook setup."
WORDS = (FIXED, CHANGED, UNVERIFIED, UNREAD)

_READ = """html => {
  const doc = new DOMParser().parseFromString(html, 'text/html'), number = text => (text || '').replace(/^\\D+/, '');
  const title = row => ((row.querySelector('.rowtitle') || row.querySelector('.gradeitemheader') || {}).textContent || '').trim();
  return {
    categories: [...doc.querySelectorAll('tr[data-category]')].map(row => (
      {id: number(row.dataset.category), parent: number(row.dataset.parentCategory), name: title(row)})),
    items: [...doc.querySelectorAll('tr.item[data-itemid]')].map(row => {
      const link = row.querySelector('a[href*="/mod/"]');
      return {category: number(row.dataset.parentCategory), name: title(row),
              cmid: link ? new URL(link.getAttribute('href'), 'https://moodle.invalid').searchParams.get('id') || '' : ''};
    })};
}"""


def tree(site) -> dict:
    """`{categories: [{id, parent, name}], items: [{category, name, cmid}]}`, in the gradebook's order. The course's own
    category is the one without a parent."""
    found = site.page.evaluate(_READ, site.request(f"{TREE}?id={site.course_id}").text())
    require(sum(not item["parent"] for item in found["categories"]) == 1, UNREAD)
    return found


def belonging(found: dict, mine: set[str]) -> tuple[list[dict], list[str]]:
    """The categories that hold activities of `mine` and no other Moodle activity, whole branches from the top, and the
    names of the ones that are only columns there. The course's own category is never one of them."""
    parents = {item["id"]: item["parent"] for item in found["categories"]}
    inside: dict[str, list[dict]] = {key: [] for key in parents}
    for item in found["items"]:
        at = item["category"]
        while at in inside:
            inside[at].append(item)
            at = parents[at]
    chosen = [item for item in found["categories"] if item["parent"] and any(one["cmid"] in mine for one in inside[item["id"]])
              and all(one["cmid"] in mine or not one["cmid"] for one in inside[item["id"]])]
    ids = {item["id"] for item in chosen}
    columns = [item["name"] for item in found["items"] if not item["cmid"] and item["category"] in ids]
    return chosen, columns


def _form(site, category: str) -> dict:
    form = site.form(f"{FORM}?courseid={site.course_id}&id={category}", {"courseid": site.course_id, "id": category})
    require(SWITCH in form["controls"], FIXED)
    return form


def _rest(form: dict) -> dict:
    return {name: value for name, value in all_values(form).items() if name not in (SWITCH, "sesskey")}


def counted(site, category: str) -> bool:
    """Whether Moodle counts this category's empty marks as 0 now."""
    return _form(site, category)["data"].get(SWITCH) != "1"


def write(site, category: str, *, count: bool) -> None:
    """Turn the switch of one category and read it back, with every other setting of the category as it was."""
    form = _form(site, category)
    if (form["data"].get(SWITCH) != "1") == count:
        raise MoodleSourceError(CHANGED)
    site.submit(FORM, form, {} if count else {SWITCH: "1"}, "submitbutton", omit=(SWITCH,))
    after = _form(site, category)
    require((after["data"].get(SWITCH) != "1") == count and _rest(after) == _rest(form), UNVERIFIED)
