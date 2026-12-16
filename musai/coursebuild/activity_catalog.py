"""A compact chooser index and the authoring instructions for one selected type."""

import re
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
                   "Use description for the full reading, with blank lines between paragraphs.", ("página",)),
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


def matches(prompt):
    # Match activity language in the request. Ignore URLs in the author's source material.
    prompt = re.sub(r"https?://\S+", "", prompt.casefold())
    return tuple(kind for kind, branch in BRANCHES.items() if any(
        re.search(r"(?<!\w)" + re.escape(alias.casefold()) + r"(?!\w)", prompt)
        for alias in (branch.title, *branch.aliases)
    ))


def authoring_branches(prompt):
    if not re.match(r"\s*(?:(?:can|could|would) you\s+)?(?:please\s+)?"
                    r"(?:create|add|build|make|crea|crear|agrega|añade)\b", prompt, re.I):
        return ()
    selected = matches(prompt)
    if not selected:
        return ()
    # Keep legacy quiz editing and restore intact.
    if re.search(r"\b(?:restore|import|move|rename|remove|edit|backup|format)\b", prompt, re.I):
        return ()
    if set(selected) & EXTENDED_KINDS or "moodle activity & resource lab" in prompt.casefold():
        return selected
    return ()
