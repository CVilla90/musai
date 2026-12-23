"""Install metadata and public assets for the MUS+AI web app."""

import hashlib
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, JSONResponse

router = APIRouter()
ASSETS = Path(__file__).with_name("assets")
ICON_SIZES = (192, 512)

#: The interface's own files (CSS, scripts, fonts, pictures), public so the signed-out landing
#: and the pending page can use them. Only this folder and only these types: nothing else in
#: `assets/` (the founder portrait has its own route) and never a template or Python file.
UI_ASSETS = ASSETS / "ui"
UI_TYPES = {
    ".css": "text/css", ".js": "text/javascript", ".woff2": "font/woff2",
    ".svg": "image/svg+xml", ".png": "image/png", ".webp": "image/webp",
    ".avif": "image/avif", ".jpg": "image/jpeg", ".ico": "image/x-icon",
}
_versions: dict[tuple[str, int, int], str] = {}


def _ui_file(path: str) -> Path:
    """The file under `UI_ASSETS` that `path` names, or 404: no `..`, no hidden files."""
    parts = path.replace("\\", "/").split("/")
    if not path or any(not part or part.startswith(".") for part in parts):
        raise HTTPException(404)
    root = UI_ASSETS.resolve()
    file = (root / Path(*parts)).resolve()
    if root not in file.parents or file.suffix.lower() not in UI_TYPES or not file.is_file():
        raise HTTPException(404)
    return file


def _version(file: Path) -> str:
    """A short content hash, recomputed only when the file's size or time changes."""
    stat = file.stat()
    key = (str(file), stat.st_mtime_ns, stat.st_size)
    if key not in _versions:
        _versions[key] = hashlib.sha256(file.read_bytes()).hexdigest()[:12]
    return _versions[key]


def ui_asset(path: str) -> str:
    """The URL a template links: `{{ ui_asset("app.css") }}` -> `/assets/ui/app.css?v=<hash>`.

    The hash changes with the content, so browsers keep a file for a year and still pick up a
    new build at once. A missing file raises, so a broken link fails in tests.
    """
    try:
        file = _ui_file(path)
    except HTTPException:
        raise FileNotFoundError(f"musai/web/assets/ui/{path} does not exist or is not a served type") from None
    return f"/assets/ui/{path}?v={_version(file)}"


@router.get("/assets/ui/{path:path}", include_in_schema=False)
def ui_file(path: str, v: str | None = None):
    file = _ui_file(path)
    headers = {"X-Content-Type-Options": "nosniff",
               "Cache-Control": ("public, max-age=31536000, immutable" if v and v == _version(file)
                                 else "no-cache")}
    if file.suffix.lower() == ".svg":
        # An SVG opened on its own runs its scripts on this origin; this one never can.
        headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    return FileResponse(file, media_type=UI_TYPES[file.suffix.lower()], headers=headers)


@router.get("/manifest.webmanifest", include_in_schema=False)
def manifest():
    return JSONResponse({
        "id": "/", "name": "MUS+AI", "short_name": "MUS+AI",
        "start_url": "/", "scope": "/", "display": "standalone",
        "background_color": "#18191a", "theme_color": "#18191a",
        "icons": [{"src": f"/app-icon-{size}.png", "sizes": f"{size}x{size}",
                   "type": "image/png"} for size in ICON_SIZES],
    }, media_type="application/manifest+json")


@router.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(ASSETS / "app-icon.ico", media_type="image/x-icon")


@router.get("/app-icon-{size}.png", include_in_schema=False)
def icon(size: int):
    if size not in ICON_SIZES:
        raise HTTPException(404)
    return FileResponse(ASSETS / f"app-icon-{size}.png", media_type="image/png")
