"""What a student put in one of Moodle's text boxes: homework typed online, a forum post, a quiz essay.

The box holds more than words. Moodle's recorder leaves the voice note inside it, and pictures are pasted into
it. `read` gives the words, the addresses of the student's own files and YouTube videos in reading order, and
whether there is something MUS+AI can't look at (a video from another site, an embedded page): a grade on half of
the work would look like any other, so the professor gets those.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import unquote, urljoin, urlsplit

from musai.grading import videos

UNSEEN = "This student's work has a video, link or file that MUS+AI can't open. Grade it in Moodle."
WORDS = (UNSEEN,)

_PLAYERS, _SHOWN = {"audio", "video"}, {"audio", "video", "source", "img", "embed", "iframe", "object"}
_LINES = {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}
#: Moodle's own emoticons and icons are pictures too, and mean nothing.
_ICONS = {"emoticon", "emoji", "icon"}


class Unread(ValueError):
    """Work that MUS+AI can't look at whole; the message says why."""


@dataclass
class Work:
    text: str = ""
    files: list[str] = field(default_factory=list)
    unseen: bool = False


class _Box(HTMLParser):
    def __init__(self, host: str, area: str):
        super().__init__(convert_charrefs=True)
        self.host, self.area = host, area
        self.words, self.files, self.unseen, self.playing, self.link = [], [], False, 0, ""

    def handle_starttag(self, tag, attrs):
        attrs = {name: value or "" for name, value in attrs}
        self.playing += tag in _PLAYERS
        if tag in _LINES:
            self.words.append("\n")
        # Moodle turns a YouTube link into a player, with the address inside one of its settings.
        seen = videos.found(" ".join(attrs.values())) if tag in _SHOWN | {"a"} else []
        self.files += [video for video in seen if video not in self.files]
        if seen:
            return
        url = attrs.get("href" if tag == "a" else "data" if tag == "object" else "src", "").strip()
        if not url or tag not in _SHOWN | {"a"}:
            return
        url = urljoin(f"https://{self.host}/", url)
        if own(url, self.host, self.area):
            if url not in self.files:
                self.files.append(url)
        elif tag == "a" and not self.playing:
            self.link = url if url.startswith("http") else ""
        elif not (tag == "img" and _ICONS & set(attrs.get("class", "").split())):
            self.unseen = True

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.playing -= tag in _PLAYERS

    def handle_endtag(self, tag):
        self.playing = max(0, self.playing - (tag in _PLAYERS))
        if tag in _LINES:
            self.words.append("\n")
        if tag == "a" and self.link:
            self.words.append(f" [link, not opened: {self.link}] ")
            self.link = ""

    def handle_data(self, data):
        if not self.playing:  # inside a player, Moodle writes the file's name: nobody typed it
            self.words.append(data)
            self.files += [video for video in videos.found(data) if video not in self.files]


def count(text: str) -> int:
    """The words the student typed; the note on a link is MUS+AI's."""
    return len(re.sub(r"\[link, not opened: [^\]]*\]", " ", text).split())


def own(url: str, host: str, area: str) -> bool:
    """One of the files Moodle keeps for this kind of work, `area` being its place ("/mod_forum/post/")."""
    parts = urlsplit(url)
    path = unquote(parts.path)
    return (parts.scheme == "https" and (parts.hostname or "").lower() == host.lower()
            and "/pluginfile.php/" in path and area in path and "/../" not in path)


def read(html: str, *, host: str, area: str) -> Work:
    box = _Box(host, area)
    box.feed(html or "")
    box.close()
    text = re.sub(r"[ \t\r\f\v\xa0]+", " ", "".join(box.words))
    return Work(re.sub(r" ?\n\s*\n+ ?", "\n\n", re.sub(r" *\n *", "\n", text)).strip(), box.files, box.unseen)
