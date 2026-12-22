"""Temporary: measures the published cloud before the Gemini relay is built on it (December 2026).

How big a request gets through, and whether a slow answer is cut off. Locked by a key whose hash is
below; the key itself is not in the repository. Remove this file once the relay replaces it.
"""

import asyncio
import hashlib
import secrets

from fastapi import APIRouter, HTTPException, Request

router = APIRouter()
_KEY_SHA256 = "bfc6c8e93903afa9ac1664c60801380377b4a708fcb935e62e8c27d7e12d2315"
LONGEST = 100


@router.post("/probe")
async def probe(request: Request, wait: int = 0):
    """Read the whole body, wait, and answer with its size. Nothing is kept."""
    offered = hashlib.sha256(request.headers.get("x-probe-key", "").encode()).hexdigest()
    if not secrets.compare_digest(offered, _KEY_SHA256):
        raise HTTPException(404)
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
    await asyncio.sleep(max(0, min(wait, LONGEST)))
    return {"bytes": size}
