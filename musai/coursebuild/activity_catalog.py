"""A compact chooser index and the authoring instructions for one selected type."""

import re
import unicodedata
from dataclasses import dataclass


@dataclass(frozen=True)
class Branch:
    title: str
    module: str
    purpose: str
    fields: tuple[str, ...]
    instructions: str
    aliases: tuple[str, ...] = ()


BRANCHES = {
    "assignment": Branch("Assignment", "assign", "Collect work", ("opens", "closes", "criteria"),
                         "Specify an online-text deliverable, professor-supplied opening and due dates, "
                         "and at least two grading criteria totaling 100 points.", ("homework", "tarea")),
    "book": Branch("Book", "book", "Teach in chapters", ("chapters",),
                   "Provide 2–6 ordered chapters with distinct titles and complete bodies.", ("libro",)),
    "choice": Branch("Choice", "choice", "Poll for one answer", ("options",),
                     "Provide 2–5 distinct answer options for one ungraded poll.", ("poll", "consulta")),
    "customcert": Branch("Custom certificate", "customcert", "Design a PDF certificate", ("items",),
                         "Provide one clearly marked sample certificate text in items[0].body. "
                         "Keep email off and use the template editor. Do not issue certificates.", ("certificado",)),
    "data": Branch("Database", "data", "Collect structured entries", ("items",),
                   "Provide 1–5 text field names and their learner-facing descriptions as items. "
                   "Leave learner records empty.", ("base de datos",)),
    "feedback": Branch("Feedback", "feedback", "Collect survey answers", ("items",),
                       "Provide one survey question as an item title and 2–5 answer options on separate "
                       "lines in its body. The survey is anonymous and results are teacher-only.", ("encuesta",)),
    "resource": Branch("File", "resource", "Share a download", ("items",),
                       "Write one original plain-text download. Use the item title as the file label and "
                       "its body as the file contents. Ask for a supported workflow if an existing file is required.", ("archivo",)),
    "folder": Branch("Folder", "folder", "Group downloads", ("items",),
                     "Write 2–5 small original plain-text downloads with distinct titles and bodies.", ("carpeta",)),
    "forum": Branch("Forum", "forum", "Host a discussion", ("closes", "criteria"),
                    "Write a prompt and reply expectations, use the requested due date, and provide "
                    "at least two grading criteria totaling 100 points.", ("discussion", "foro")),
    "glossary": Branch("Glossary", "glossary", "Build a shared dictionary", ("items",),
                       "Provide 1–5 sample terms and definitions as items. Use a secondary glossary with auto-linking off.", ("glosario",)),
    "imscp": Branch("IMS content package", "imscp", "Display packaged HTML", ("items",),
                    "Provide one item with a title and teaching text. MUS+AI packages original content into an IMS ZIP.", ("ims",)),
    "hvp": Branch("Interactive Content", "hvp", "Run an H5P interaction", ("items",),
                  "Provide one statement that is factually true and an explanation as the item title and body. "
                  "MUS+AI creates a True/False H5P interaction with True as the key.", ("h5p",)),
    "lesson": Branch("Lesson", "lesson", "Guide learners through pages", ("items",),
                     "Provide one complete content page as an item. Give it a clear title and include "
                     "a model, practice prompt, and self-check in its body.", ("lección",)),
    "page": Branch("Page", "page", "Publish one reading", (),
                   "Use description for the full reading, with blank lines between paragraphs.",
                   ("página", "una lectura", "dos lecturas", "tres lecturas", "a reading")),
    "quiz": Branch("Quiz", "quiz", "Assess with questions", ("questions", "shuffle", "opens", "closes", "limit_minutes", "attempts"),
                   "Write the requested questions, defaulting to five multiple-choice questions with shuffled answers. "
                   "Use a zero-based correct choice index and leave truth null and pairs empty. Only set requested timing.", ("cuestionario",)),
    "scorm": Branch("SCORM package", "scorm", "Launch tracked packaged content", ("items",),
                    "Provide one item with a title and teaching text. MUS+AI builds a one-SCO SCORM 1.2 ZIP "
                    "with a completion control.", ("scorm",)),
    "label": Branch("Text and media area", "label", "Place text inline on the tab",
                    ("background_color", "text_color", "accent_color", "gradient_colors", "description_layout"),
                    "Write a short inline heading and text. When the professor names colors or asks for a colorful look, "
                    "set background_color, text_color and accent_color as six-digit hex colors; for a multicolor or "
                    "rainbow look add 2 to 4 more in gradient_colors, otherwise leave it []. description_layout: card, "
                    "callout (a compact tip box) or banner (a title strip).", ("label", "etiqueta")),
    "url": Branch("URL", "url", "Link to an HTTPS resource", ("external_url",),
                  "Use the HTTPS URL explicitly supplied by the professor. Ask for it when absent.", ("link", "enlace")),
    "wiki": Branch("Wiki", "wiki", "Co-edit a reference page", ("items",),
                   "Provide one item with the first page title and its starter text for a collaborative wiki."),
    "workshop": Branch("Workshop", "workshop", "Set up peer assessment", ("items",),
                       "Provide two items in order: submission instructions and peer-review instructions. "
                       "Leave the workshop in Setup for teacher review of grading criteria.", ("taller",)),
}

EXTENDED_KINDS = frozenset(BRANCHES) - {"assignment", "book", "choice", "forum", "label", "quiz"}
MODULES = {key: branch.module for key, branch in BRANCHES.items()}


def index():
    return {kind: f"{branch.title} — {branch.purpose}" for kind, branch in BRANCHES.items()}


def _plain(text):
    """Lower case, without accents or web addresses: people type "pagina" and "leccion"."""
    text = "".join(char for char in unicodedata.normalize("NFKD", re.sub(r"https?://\S+", "", text))
                   if not unicodedata.combining(char))
    return " ".join(text.casefold().split())


#: Text the request is about, not something to create: "un quiz de una lectura", "a quiz about a reading".
_ABOUT = r"(?<!\bde )(?<!sobre )(?<!\bcon )(?<!from )(?<!about )(?<!\bon )(?<!with )"


def matches(prompt):
    """The activity types a request names, one or several of each."""
    prompt = _plain(prompt)
    return tuple(kind for kind, branch in BRANCHES.items() if any(
        re.search((_ABOUT if " " in alias and kind == "page" else r"(?<!\w)") + re.escape(_plain(alias)) + r"(?:e?s)?(?!\w)", prompt)
        for alias in (branch.title, *branch.aliases)
    ))


_A = r"(?:an?|another|some|una?|un[oa]s|otr[oa]s?|varios|varias|\d+|two|three|four|five|dos|tres|cuatro|cinco)"
#: "Crea…", "prepárame…", "¿puedes diseñar…", in any part of the request.
_CREATE = re.compile(r"\b(?:create|creating|add|build|write|design|generate|prepare|draft|set up|"
                     r"crea|crear|creame|creen?|cree|agreg\w+|anad\w+|gener[ae]\w*|prepar[ae]\w*|elabor[ae]\w*|disen[ae]\w*|"
                     r"escrib[ae]\w*|escribir\w*|redact[ae]\w*|arm[ae]|armar|armame|inclu[iy]\w+|incorpor[ae]\w*)\b")
#: Verbs and wishes that create only with "a", "una" or a number behind: "haz una página", "necesito dos foros".
_MAKE = re.compile(r"\b(?:make|give|leave|put|post|need|want|like|haz\w*|hacer\w*|hag[ao]\w*|pon\w*|dej[ae]\w*|sub[ei]\w*|"
                   r"necesit\w+|quier\w+|quisiera|ocup[oa]\w*|gustaria|falta)\s+(?:\w+\s+){0,2}?" + _A + r"\s")
#: What changes something that is there already, or brings it from a file, stays with the general recipe.
_CHANGES = re.compile(r"\b(?:restore|import|move|rename|remove|delete|edit|backup|format|hide|restaura\w*|importa|importar|"
                      r"mueve\w*|mover\w*|renombra\w*|quita\w*|elimina\w*|borra\w*|edita\w*|respald\w*|formato|oculta\w*)\b")


#: "Add my Zoom link to the welcome label": new words in a label that is already there, not something new.
_IN_A_LABEL = re.compile(r"\b(?:to|in|into|on|of|en|a|al|de|del)\s+(?:the|that|this|my|la|esa|esta|mi)\s+(?:\w+\s+){0,3}?(?:label|etiqueta)\b")


def authoring_branches(prompt):
    """The recipes for a request to create something, however it is said. Everything is reviewed before Moodle."""
    plain = _plain(prompt)
    if not (_CREATE.search(plain) or _MAKE.search(plain)) or _CHANGES.search(plain):
        return ()
    selected = matches(prompt)
    if set(selected) <= {"label", "url"} and _IN_A_LABEL.search(plain):
        return ()
    if set(selected) & EXTENDED_KINDS or selected and "moodle activity & resource lab" in plain:
        return selected
    return ()
