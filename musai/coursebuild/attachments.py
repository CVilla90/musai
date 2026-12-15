"""Pictures a professor attaches to a Course Assistant request.

Every picture is decoded and re-encoded before it is stored, so what reaches Moodle is a plain
JPEG or PNG: no phone metadata (GPS position, camera serial), turned upright, and at most
MAX_SIDE pixels on its longest side. The stored file is named by its hash, and the request keeps
only that description, never the original bytes or the professor's file path.
"""

import hashlib
import io
import re
import unicodedata
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

ROOT = Path(__file__).resolve().parent.parent.parent / "uploads" / "assistant"
MAX_UPLOAD = 10 * 1024 * 1024
MAX_SIDE = 1600
ACCEPTED = ".jpg,.jpeg,.png,.webp,.gif"
_TYPES = {"image/jpeg": ".jpg", "image/png": ".png"}


class PictureRefused(ValueError):
    """A picture the professor can fix: the message says what to do."""


def _stem(filename: str) -> str:
    text = unicodedata.normalize("NFKD", Path(filename or "").stem).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-")[:40] or "picture"


def _folder(professor_id: int) -> Path:
    return ROOT / str(int(professor_id))


def save(professor_id: int, filename: str, data: bytes) -> dict:
    """Validate, clean and store one picture. Returns the description kept with the request."""
    if not data:
        raise PictureRefused("The picture is empty. Choose the file again.")
    if len(data) > MAX_UPLOAD:
        raise PictureRefused("The picture is larger than 10 MB. Choose a smaller one.")
    try:
        with Image.open(io.BytesIO(data)) as probe:
            probe.verify()
        with Image.open(io.BytesIO(data)) as source:
            if source.format not in ("JPEG", "PNG", "WEBP", "GIF", "MPO"):
                raise PictureRefused("Attach a JPG, PNG, WebP or GIF picture.")
            picture = ImageOps.exif_transpose(source)
            picture.thumbnail((MAX_SIDE, MAX_SIDE))
            transparent = picture.mode in ("RGBA", "LA", "PA") or (
                picture.mode == "P" and "transparency" in picture.info)
            out = io.BytesIO()
            if transparent:
                picture.convert("RGBA").save(out, "PNG", optimize=True)
                mime = "image/png"
            else:
                picture.convert("RGB").save(out, "JPEG", quality=86, optimize=True)
                mime = "image/jpeg"
            width, height = picture.size
    except PictureRefused:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise PictureRefused("Attach a JPG, PNG, WebP or GIF picture.") from None
    blob = out.getvalue()
    digest = hashlib.sha256(blob).hexdigest()
    ext = _TYPES[mime]
    folder = _folder(professor_id)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{digest}{ext}"
    if not path.is_file():
        partial = path.with_suffix(ext + ".part")
        partial.write_bytes(blob)
        partial.replace(path)
    return {"sha256": digest, "name": f"{_stem(filename)}{ext}", "mime": mime,
            "width": width, "height": height, "bytes": len(blob)}


def load(professor_id: int, picture: dict) -> bytes:
    """The stored bytes of a picture description, checked against its hash."""
    digest = str(picture.get("sha256") or "")
    ext = _TYPES.get(str(picture.get("mime") or ""))
    if not re.fullmatch(r"[0-9a-f]{64}", digest) or not ext:
        raise PictureRefused("The attached picture is no longer available. Attach it again.")
    path = _folder(professor_id) / f"{digest}{ext}"
    try:
        blob = path.read_bytes()
    except OSError:
        raise PictureRefused("The attached picture is no longer available. Attach it again.") from None
    if hashlib.sha256(blob).hexdigest() != digest:
        raise PictureRefused("The attached picture is no longer available. Attach it again.")
    return blob


def for_prompt(picture: dict | None) -> dict | None:
    """What Gemini is told about the picture: only its shape.

    Not its bytes, hash or file name: given "carlos-villa.jpg" with a request from Ana López, Gemini
    refused because the names did not match. File names are arbitrary and can carry personal data.
    """
    if not picture:
        return None
    shape = "portrait" if picture["height"] > picture["width"] * 1.1 else (
        "landscape" if picture["width"] > picture["height"] * 1.1 else "square")
    return {"attached": True, "shape": shape}
