"""A student's video on YouTube, handed in as a link in homework, a forum post or a quiz essay.

Gemini opens public YouTube videos by their address, and only those: an unlisted one plays for whoever has the link
and still can't be graded. YouTube's own page says whether a video is public and how long it is, so a link that
won't work, or a video too long to pay for, is found before anything is sent to the AI.
"""

from __future__ import annotations

import re
from urllib.parse import urlencode

TYPE = "video/youtube"
#: The most of one student's video sent for a grade, all their videos together. A minute costs about 6,000 tokens.
MAX_SECONDS = 10 * 60
LINK = re.compile(r"(?:https?:)?//(?:www\.|m\.|music\.)?(?:youtube(?:-nocookie)?\.com/(?:watch\?(?:[^\s\"'<>#]*&)?v=|embed/|"
                  r"shorts/|live/|v/)|youtu\.be/)([\w-]{11})(?![\w-])", re.I)

NOT_PUBLIC = "This YouTube video isn't public, or it was removed. Ask the student to make it public."
TOO_LONG = "This student's videos are longer than 10 minutes. Watch them on YouTube."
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
    """Adds `seconds` to every video in `items`, asking YouTube without anyone's session. `Unwatched` when one can't
    be graded."""
    from playwright.sync_api import Error

    waiting = [item for item in items if item["content_type"] == TYPE]
    if not waiting:
        return
    outside = context.browser.new_context(locale="en-US")
    try:
        left = MAX_SECONDS
        for item in waiting:
            try:
                known = outside.request.get("https://www.youtube.com/oembed?" + urlencode({"url": item["url"], "format": "json"}),
                                            timeout=15000)
                page = outside.request.get(item["url"] + "&hl=en", timeout=20000).text() if known.ok else ""
            except Error:
                raise Unwatched(UNCHECKED) from None
            if known.status in (400, 401, 403, 404) or re.search(r'"is(?:Unlisted|Private)":true', page):
                raise Unwatched(NOT_PUBLIC)
            length = re.search(r'"videoDetails":\{"videoId":"' + re.escape(item["url"][-11:]) + r'".{0,2000}?"lengthSeconds":"(\d+)"',
                               page, re.S)
            if not length or not int(length[1]):  # a live broadcast has no length yet
                raise Unwatched(UNCHECKED)
            item["seconds"] = int(length[1])
            left -= item["seconds"]
            if left < 0:
                raise Unwatched(TOO_LONG)
    finally:
        outside.close()


def part(item: dict):
    """The video as Gemini takes it. The end is written so that the relay can tell what it may cost."""
    from google.genai import types

    return types.Part(file_data=types.FileData(file_uri=item["url"]),
                      video_metadata=types.VideoMetadata(start_offset="0s", end_offset=f"{item['seconds']}s"))
