"""Published versions of the desktop app: where they are, and the line that names the newest one.

The owner pastes that line in Admin, Settings: the version, a space, and the SHA-256 of its list of
files (`releases.win.json`), which holds the SHA-256 of each file. The release job prints it. Apps
read it at each check-in, so a file changed on GitHub afterwards is refused.
"""

import re

ADDRESS = "https://github.com/CVilla90/musai/releases/download"
FEED = "releases.win.json"
_LINE = re.compile(r"(\d{1,4}\.\d{1,4}\.\d{1,4}(?:-[0-9A-Za-z.]{1,30})?) ([0-9a-f]{64})")


def parse(line: str | None) -> tuple[str, str] | None:
    """`(version, sha256)`, or None when nothing is published."""
    found = _LINE.fullmatch((line or "").strip())
    return found.groups() if found else None


def installer(line: str | None) -> str:
    """The address of the newest installer, or "" when nothing is published."""
    newest = parse(line)
    return f"{ADDRESS}/v{newest[0]}/MUSAI-win-Setup.exe" if newest else ""
