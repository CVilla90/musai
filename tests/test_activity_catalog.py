import json
from io import BytesIO
from zipfile import ZipFile

import pytest

from musai.coursebuild import activity_catalog, content_activities, content_agent


SNAPSHOT = {
    "format": "onetopic", "formats": ["onetopic"], "introduction_authoring": True,
    "sections": [{"id": "22", "name": "Practice", "visible": False}], "quizzes": [],
}


def proposal(kind, **kwargs):
    return json.dumps({"message": "Ready for review", "actions": [
        {"kind": kind, "name": "Campus practice", "section": "section:22",
         "description": "Read the example.", **kwargs},
    ]})


def test_selected_branch_exposes_only_needed_fields():
    assert len(activity_catalog.index()) == 20
    branches = activity_catalog.authoring_branches("Create a Glossary of campus words.")
    assert branches == ("glossary",)
    system, schema = content_agent.activity_prompt(branches)
    fields = schema["properties"]["actions"]["items"]["properties"]
    assert fields["kind"]["enum"] == ["section", "glossary"]
    assert set(fields) == {"kind", "name", "section", "description", "items"}
    assert "SCORM" not in system and "auto-linking" in system


@pytest.mark.parametrize("prompt, kinds", [
    ("Crea una página con la gramática en la Unidad 2", ("page",)), ("Por favor crea una pagina de lectura", ("page",)),
    ("Hola, haz una página con la gramática", ("page",)), ("Necesito un glosario para la Unidad 1", ("glossary",)),
    ("Quiero agregar un glosario", ("glossary",)), ("Hazme dos páginas sobre viajes", ("page",)),
    ("Prepara la semana 3 sobre viajes: una lectura y un quiz", ("page", "quiz")),
    ("Agrega una leccion sobre el verbo to be", ("lesson",)), ("Can you make a page with the grammar?", ("page",)),
    ("I need a glossary for Unit 1", ("glossary",)),
    # the general recipe knows these already, and everything that is there already is not a creation
    ("Crea un cuestionario de una lectura que ya vimos", ()), ("Haz un quiz con 5 preguntas", ()),
    ("Haz que la página cuente en el Parcial 1", ()), ("Mueve la página a la Unidad 2", ()),
    # new words in a label that is there; a new label with another thing is still a creation
    ("Add my Zoom link to the welcome label: https://zoom.us/j/1", ()),
    ("Agrega el enlace https://zoom.us/j/1 a la etiqueta de bienvenida", ()),
    ("Crea un wiki y una etiqueta en la Semana 1", ("label", "wiki")),
    ("Cambia el nombre de la página", ()), ("Rename the page", ()), ("Crea una copia y elimina la página", ()),
])
def test_a_request_to_create_is_understood_however_it_is_said(prompt, kinds):
    assert activity_catalog.authoring_branches(prompt) == kinds


def test_additional_types_require_a_selected_hidden_pilot_branch():
    raw = proposal("glossary", items=[{"title": "Library", "body": "A place to read."}])
    for snapshot, options in [
        (SNAPSHOT, {"hidden": True}),
        (SNAPSHOT, {"hidden": False, "activity_branches": ("glossary",)}),
        ({**SNAPSHOT, "introduction_authoring": False}, {"hidden": True, "activity_branches": ("glossary",)}),
        (SNAPSHOT, {"hidden": True, "activity_branches": ("wiki",)}),
    ]:
        with pytest.raises(content_agent.ReviewError):
            content_agent.validated(raw, snapshot, **options)
    action, = content_agent.validated(raw, SNAPSHOT, hidden=True, activity_branches=("glossary",)).actions
    assert action.section_id == "22" and action.items[0].title == "Library"


@pytest.mark.parametrize("kind", ["imscp", "scorm"])
def test_package_contains_a_manifest_and_escapes_authored_text(kind):
    raw = proposal(kind, items=[{"title": "Campus & class", "body": "<script>alert(1)</script>"}])
    action, = content_agent.validated(raw, SNAPSHOT, hidden=True, activity_branches=(kind,)).actions
    with ZipFile(BytesIO(content_activities._package(action))) as package:
        assert set(package.namelist()) == {"imsmanifest.xml", "index.html"}
        manifest = package.read("imsmanifest.xml")
        assert b"Campus &amp; class" in manifest and b'identifierref="page"' in manifest
        assert (b"adlcp:scormtype" in manifest) == (kind == "scorm")
        assert b"<script>alert(1)" not in package.read("index.html")
