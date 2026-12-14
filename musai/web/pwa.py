"""Install metadata and public assets for the MUS+AI web app."""

from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, JSONResponse

router = APIRouter()
ASSETS = Path(__file__).with_name("assets")
ICON_SIZES = (192, 512)


@router.get("/manifest.webmanifest", include_in_schema=False)
def manifest():
    return JSONResponse({
        "id": "/", "name": "MUS+AI", "short_name": "MUS+AI",
        "start_url": "/", "scope": "/", "display": "standalone",
        "background_color": "#18191a", "theme_color": "#18191a",
        "icons": [{"src": f"/app-icon-{size}.png", "sizes": f"{size}x{size}",
                   "type": "image/png"} for size in ICON_SIZES],
    }, media_type="application/manifest+json")


@router.get("/app-icon-{size}.png", include_in_schema=False)
def icon(size: int):
    if size not in ICON_SIZES:
        raise HTTPException(404)
    return FileResponse(ASSETS / f"app-icon-{size}.png", media_type="image/png")
