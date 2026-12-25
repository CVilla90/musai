"""A student's voice note: recorded in Moodle's own editor, or uploaded as an audio file.

Moodle's recorder puts the sound inside the text the student writes (homework, a forum post, a quiz essay),
never as an attached file, and the browser chooses the format: OGG, WebM or MP4. A phone's recorder saves M4A or
MP3, and some save an MP4 with no picture in it. So a recording is known by its own bytes, never by its name or
by what Moodle calls it: Moodle says "video" for a WebM or MP4 that only has sound.

Before a recording goes to the AI, a page of the browser that is already open plays it silently and says how
long it is and whether there is any sound in it. An empty recording (a microphone that never worked) would get
an invented answer, and a very long one costs real money: both are left for the professor.
"""

from __future__ import annotations

import base64
import re
from pathlib import Path

#: Every format Gemini is given, and the file ending used on disk.
TYPES = {"audio/wav": ".wav", "audio/mp3": ".mp3", "audio/ogg": ".ogg", "audio/aac": ".aac", "audio/flac": ".flac",
         "audio/mp4": ".m4a", "audio/webm": ".webm"}
#: The most of one student's voice sent for a grade, all their recordings together.
MAX_SECONDS = 15 * 60
#: The loudest tenth of a second when nobody speaks; the same measure as the chat's microphone.
SILENCE = 120

TOO_LONG = "This student's recordings are longer than 15 minutes. Listen to them in Moodle."
SILENT = "This recording has no sound in it. Ask the student to record it again."
UNOPENED = "MUS+AI could not open this recording. Listen to it in Moodle."
WORDS = (TOO_LONG, SILENT, UNOPENED)


class Unheard(ValueError):
    """A recording that can't be graded; the message says why."""


def sniff(body: bytes) -> str:
    """The sound's type from its bytes, or "" for anything else, a video with a picture included."""
    if body[:4] == b"RIFF" and body[8:12] == b"WAVE":
        return "audio/wav"
    if body[:4] == b"OggS":
        return "audio/ogg" if b"OpusHead" in body[:512] or b"\x01vorbis" in body[:512] else ""
    if body[:4] == b"fLaC":
        return "audio/flac"
    if body[4:8] == b"ftyp":
        tracks = {match[1] for match in re.finditer(rb"hdlr.{8}(soun|vide)", body, re.S)}
        return "audio/mp4" if tracks == {b"soun"} else ""
    if body[:4] == b"\x1aE\xdf\xa3":
        start = body[:65536]
        return "audio/webm" if re.search(rb"A_(OPUS|VORBIS)", start) and not re.search(rb"V_[A-Z]", start) else ""
    if body[:3] == b"ID3":
        return "audio/mp3"
    if len(body) > 3 and body[0] == 0xFF and body[1] & 0xE0 == 0xE0:  # an MPEG sound frame: AAC says layer 0, MP3 never does
        if body[1] & 0xF6 == 0xF0:
            return "audio/aac"
        return "audio/mp3" if body[1] & 0x06 and body[2] & 0x0C != 0x0C and body[2] & 0xF0 != 0xF0 else ""
    return ""


#: A recorder's WebM has no length written in it: jumping past the end makes the browser find it.
_LISTEN = """async ([data, type, limit]) => {
  const bytes = Uint8Array.from(atob(data), letter => letter.charCodeAt(0));
  const player = new Audio();
  const seconds = await new Promise(done => {
    const known = () => Number.isFinite(player.duration) && done(player.duration);
    player.onerror = () => done(null);
    player.ondurationchange = known;
    player.onloadedmetadata = () => { if (!Number.isFinite(player.duration)) player.currentTime = 1e101; };
    setTimeout(() => done(null), 20000);
    player.src = URL.createObjectURL(new Blob([bytes], {type}));
  });
  URL.revokeObjectURL(player.src);
  if (seconds === null || seconds > limit) return {seconds};
  try {
    const sound = await new OfflineAudioContext(1, 1, 16000).decodeAudioData(bytes.buffer);
    let loudest = 0;
    for (let c = 0; c < sound.numberOfChannels; c++) {
      const wave = sound.getChannelData(c);
      for (let at = 0; at < wave.length; at += 1600) {
        const end = Math.min(at + 1600, wave.length);
        let sum = 0;
        for (let i = at; i < end; i++) sum += wave[i] * wave[i];
        loudest = Math.max(loudest, Math.sqrt(sum / (end - at)));
      }
    }
    return {seconds: sound.duration, loudest: loudest * 32768};
  } catch { return {seconds: null}; }
}"""


def listen(context, items: list[dict]) -> None:
    """Adds `seconds` and `silent` to every recording in `items`, with a browser page of its own. `Unheard` when
    they can't be graded: too long together, impossible to open, or every one of them silent."""
    waiting = [item for item in items if item["content_type"] in TYPES]
    if not waiting:
        return
    page = context.new_page()
    try:
        left = MAX_SECONDS
        for item in waiting:
            data = base64.b64encode(Path(item["path"]).read_bytes()).decode()
            heard = page.evaluate(_LISTEN, [data, item["content_type"], left])
            seconds = heard["seconds"]
            if not seconds:
                raise Unheard(UNOPENED)
            if seconds > left:
                raise Unheard(TOO_LONG)
            left -= seconds
            item |= {"seconds": round(seconds), "silent": heard["loudest"] < SILENCE}
    finally:
        page.close()
    if all(item["silent"] for item in waiting):
        raise Unheard(SILENT)
