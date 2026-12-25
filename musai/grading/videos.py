"""A student's video on YouTube, handed in as a link in homework, a forum post or a quiz essay.

Gemini opens public YouTube videos by their address, and only those: an unlisted one plays for whoever has the link
and still can't be graded. YouTube's own page says whether a video is public and how long it is, so a link that
won't work, or a video too long to pay for, is found before anything is sent to the AI.

A link can also be a source: an essay that cites a documentary is graded by its words, and the video stays a link.
"""

from __future__ import annotations

import re
from urllib.parse import urlencode

TYPE = "video/youtube"
#: The most of one student's video sent for a grade, all their videos together. A minute costs about 6,000 tokens.
MAX_SECONDS = 10 * 60
#: The most videos Gemini takes at once.
MAX_VIDEOS = 10
#: Directions that ask for a video, or for something spoken.
ASKED = re.compile(r"\bv[ií]deo|\byou\s?tube\b|\bvlog|\bfilm|\bgr[aá]b(?:a(?!do)|e)|\brecord (?:your|a |an )|\boral|\bspeak|"
                   r"\bhabl|\bexpo(?:n|si)|\bpitch\b|\bpodcast", re.I)
#: A written work of at least these words stands by itself when the directions ask for nothing spoken.
WRITTEN = 20
LINK = re.compile(r"(?:https?:)?//(?:www\.|m\.|music\.)?(?:youtube(?:-nocookie)?\.com/(?:watch\?(?:[^\s\"'<>#]*&)?v=|embed/|"
                  r"shorts/|live/|v/)|youtu\.be/)([\w-]{11})(?![\w-])", re.I)

NOT_PUBLIC = "This YouTube video isn't public, or it was removed. Ask the student to make it public."
TOO_LONG = "This student's videos last more than 10 minutes, or there are more than 10. Watch them on YouTube."
UNCHECKED = "YouTube didn't answer about this student's video. Try again later, or watch it on YouTube."
WORDS = (NOT_PUBLIC, TOO_LONG, UNCHECKED)


class Unwatched(ValueError):
    """A video that can't be graded; the message says why."""


def address(video: str) -> str:
    return f"https://www.youtube.com/watch?v={video}"


def found(text: str) -> list[str]:
    """The addresses of the YouTube videos in a text, each once, written the one way Gemini and the relay take."""
    return list(dict.fromkeys(address(video) for video in LINK.findall((text or "").replace("\\/", "/"))))


def look(context, items: list[dict]) -> None:
    """Adds to every video in `items` its `seconds`, or the `problem` it would have, asking YouTube without anyone's
    session. Whether a problem matters is for `handed_in`, which knows what the student was asked for."""
    from playwright.sync_api import Error

    waiting = [item for item in items if item["content_type"] == TYPE]
    if not waiting:
        return
    outside = context.browser.new_context(locale="en-US")
    try:
        for item in waiting:
            try:
                known = outside.request.get("https://www.youtube.com/oembed?" + urlencode({"url": item["url"], "format": "json"}),
                                            timeout=15000)
                page = outside.request.get(item["url"] + "&hl=en", timeout=20000).text() if known.ok else ""
            except Error:
                item["problem"] = UNCHECKED
                continue
            if known.status in (400, 401, 403, 404) or re.search(r'"is(?:Unlisted|Private)":true', page):
                item["problem"] = NOT_PUBLIC
                continue
            length = re.search(r'"videoDetails":\{"videoId":"' + re.escape(item["url"][-11:]) + r'".{0,2000}?"lengthSeconds":"(\d+)"',
                               page, re.S)
            if length and int(length[1]):
                item["seconds"] = int(length[1])
            else:  # a live broadcast has no length yet
                item["problem"] = UNCHECKED
    finally:
        outside.close()


def handed_in(groups: list[list[dict]], directions: str, words: int = 0) -> list[list[dict]]:
    """One student's files as they are graded: the videos that are their work stay, and one they only cite, or that
    came in the directions, becomes a line with its address. `Unwatched` when a video of theirs can't be graded.
    `words` is how much they wrote."""
    items = [item for group in groups for item in group]
    others = words >= WRITTEN or any(item["content_type"] not in (TYPE, "text/plain") for item in items)
    given, asked = found(directions), bool(ASKED.search(directions))

    def cited(item):
        return item["url"] in given or (others and not asked)

    theirs = [item for item in items if item["content_type"] == TYPE and not cited(item)]
    for item in theirs:
        if item.get("problem"):
            raise Unwatched(item["problem"])
    if len(theirs) > MAX_VIDEOS or sum(item["seconds"] for item in theirs) > MAX_SECONDS:
        raise Unwatched(TOO_LONG)
    return [[{**item, "content_type": "text/plain", "text": f"[A YouTube link, not opened: {item['url']}]"}
             if item["content_type"] == TYPE and cited(item) else item for item in group] for group in groups]


def part(item: dict):
    """The video as Gemini takes it. The end is written so that the relay can tell what it may cost."""
    from google.genai import types

    return types.Part(file_data=types.FileData(file_uri=item["url"]),
                      video_metadata=types.VideoMetadata(start_offset="0s", end_offset=f"{item['seconds']}s"))
