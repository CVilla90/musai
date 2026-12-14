"""Private, content-addressed cache for workbook vision evidence.

Only successful structured evidence is cached.  Grades are deliberately *not* cached: the
deterministic scorer runs again on every read, so a rubric change cannot leave an old total behind.
The key binds the evidence to the exact student artifacts, clean reference, profile, prompt,
rubric, model and expected-name check.  Paths, filenames and student names are never written to
the cache metadata.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any


CACHE_FORMAT = "musai-workbook-vision-v1"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def cache_identity(
    download: dict,
    *,
    reference_path: str | Path,
    workbook_profile: str,
    prompt_version: str,
    rubric_version: str,
    model: str,
) -> tuple[str, dict[str, Any]]:
    """Return a stable key plus non-identifying metadata for one evidence request."""
    reference = Path(reference_path)
    if not reference.is_file():
        raise ValueError("The clean workbook reference image is missing.")

    artifacts = []
    for item in download.get("artifacts") or []:
        path = Path(str(item.get("path") or ""))
        if not path.is_file():
            raise ValueError("A complete private artifact download is required.")
        actual_hash = _sha256(path)
        declared_hash = str(item.get("sha256") or "").strip().lower()
        if declared_hash and declared_hash != actual_hash:
            raise ValueError("A workbook artifact no longer matches its recorded SHA-256 hash.")
        artifacts.append({
            "sha256": actual_hash,
            "bytes": path.stat().st_size,
            "content_type": str(item.get("content_type") or ""),
        })
    if not artifacts:
        raise ValueError("A complete private artifact download is required.")

    # The expected name affects the model's identity decision.  Bind it without persisting it.
    expected_name_hash = hashlib.sha256(
        str(download.get("full_name") or "").strip().casefold().encode("utf-8")
    ).hexdigest()
    identity = {
        "format": CACHE_FORMAT,
        "workbook_profile": workbook_profile,
        "prompt_version": prompt_version,
        "rubric_version": rubric_version,
        "model": model,
        "reference_sha256": _sha256(reference),
        "expected_name_sha256": expected_name_hash,
        "artifacts": artifacts,
    }
    canonical = json.dumps(
        identity, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest(), identity


class VisionCache:
    """Small JSON cache with atomic writes and fail-closed reads."""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def path_for(self, key: str) -> Path:
        if len(key) != 64 or any(ch not in "0123456789abcdef" for ch in key):
            raise ValueError("Invalid workbook vision cache key.")
        return self.root / key[:2] / f"{key}.json"

    def load(self, key: str) -> dict[str, Any] | None:
        path = self.path_for(key)
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None
        if (payload.get("format") != CACHE_FORMAT or payload.get("key") != key or
                not isinstance(payload.get("evidence"), dict)):
            return None
        return payload

    def store(
        self,
        key: str,
        *,
        identity: dict[str, Any],
        evidence: dict[str, Any],
        tokens_in: int,
        tokens_out: int,
    ) -> Path:
        path = self.path_for(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "format": CACHE_FORMAT,
            "key": key,
            "created_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
            "identity": identity,
            "evidence": evidence,
            "source_tokens_in": int(tokens_in),
            "source_tokens_out": int(tokens_out),
        }
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2),
            encoding="utf-8",
        )
        os.replace(temporary, path)
        return path
