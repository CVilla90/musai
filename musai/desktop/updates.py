"""Updates of the installed app (Velopack).

After each check-in and sign-in, `look` downloads the version the owner published, checks every file, and leaves
it ready. It is installed when the professor presses "Restart to update", or at the next start.
Never while MUS+AI is working. Run from the source code, everything here does nothing.
"""

import hashlib
import json
import logging
import re
import sys
import threading

from musai import paths, releases

STEPS = ("", "downloading", "ready", "failed")
_log = logging.getLogger("uvicorn.error")
_guard = threading.Lock()
_step, _version, _ready = "", "", None


def installed() -> bool:
    return bool(getattr(sys, "frozen", False))


def _manager():
    import velopack

    paths.UPDATES.mkdir(exist_ok=True)
    return velopack.UpdateManager(str(paths.UPDATES))


def now() -> dict:
    """What the pages show."""
    return {"step": _step, "version": _version}


def _fetch(address: str, name: str, sha256: str) -> None:
    import httpx

    target, partial = paths.UPDATES / name, paths.UPDATES / "partial"
    seen = hashlib.sha256()
    with httpx.stream("GET", f"{address}/{name}", follow_redirects=True, timeout=60) as answer, partial.open("wb") as file:
        answer.raise_for_status()
        for piece in answer.iter_bytes(1 << 18):
            seen.update(piece)
            file.write(piece)
    if seen.hexdigest() != sha256.lower():
        partial.unlink()
        raise ValueError(f"{name} is not the published file")
    partial.replace(target)


def look(line: str | None = None, address: str = releases.ADDRESS) -> str:
    """Leave the published version ready to install. Returns the step it ended in."""
    global _step, _version, _ready
    if line is None:
        line = _published()
    newest = releases.parse(line)
    if not installed():
        return _step
    if newest is None:
        with _guard:
            _step, _version, _ready = "", "", None  # the owner took it back: nothing is offered any more
        return _step
    with _guard:
        version, sha256 = newest
        if _step == "ready" and _version == version:
            return _step
        try:
            manager = _manager()
            for old in (*paths.UPDATES.glob("*.nupkg"), paths.UPDATES / releases.FEED):
                old.unlink(missing_ok=True)
            address = f"{address}/v{version}"
            _fetch(address, releases.FEED, sha256)
            found = manager.check_for_updates()
            if found is None:  # this one is the newest
                _step, _version, _ready = "", "", None
                return _step
            if found.TargetFullRelease.Version != version:
                raise ValueError("the list of files names another version")
            _step, _version, _ready = "downloading", version, None
            files = json.loads((paths.UPDATES / releases.FEED).read_text("utf-8-sig"))["Assets"]
            sums = {file["FileName"]: file["SHA256"] for file in files}
            # The small file holds the changes since one version, which the list names too. After skipping one, the whole.
            since = {file.get("Version") for file in files if file.get("Type") == "Full"} - {version}
            changes = found.DeltasToTarget if not since or manager.get_current_version() in since else []

            def bring(files):
                for file in files:
                    if not re.fullmatch(r"[\w.-]+\.nupkg", file.FileName):
                        raise ValueError("a file has an unexpected name")
                    _fetch(address, file.FileName, sums[file.FileName])
                manager.download_updates(found)

            try:
                bring(changes or [found.TargetFullRelease])
            except Exception as error:
                if not changes:
                    raise
                # Only the changes are small, but they need every step in between; the whole version doesn't.
                _log.info("update: the changes alone were not enough (%s)", type(error).__name__)
                bring([found.TargetFullRelease])
            _step, _ready = "ready", found
            _log.info("update: %s is ready", version)
        except Exception as error:  # no internet, or a wrong file: the next check-in tries again
            _step = "failed"
            _log.warning("update: %s could not be prepared (%s: %s)", version, type(error).__name__, str(error)[:200])
        return _step


def _published() -> str | None:
    from musai.desktop import account

    return account.told().get("release")


def begin() -> None:
    """`look` without making a page wait."""
    if installed() and not _guard.locked():
        threading.Thread(target=look, name="musai-update", daemon=True).start()


def restart(arguments: list[str] | None = None) -> bool:
    """Install as soon as this program closes, and open again. The caller closes it. A small window
    shows the progress, in the language of Windows."""
    if _ready is None:
        return False
    _manager().wait_exit_then_apply_updates(_ready, silent=False, restart=True, restart_args=arguments or [])
    return True


def install_waiting(arguments: list[str]) -> None:
    """At the start, before anything opens: install a version that was left ready. Does not return
    when there is one. Each version is tried once, so one that won't install can't stop the app. Only the version
    the owner publishes now: one that was downloaded and then taken back stays out."""
    if not installed():
        return
    try:
        manager = _manager()
        waiting = manager.get_update_pending_restart()
        tried = paths.UPDATES / "tried.txt"
        if waiting is None or waiting.Version != (releases.parse(_published()) or ("",))[0] or (tried.exists() and tried.read_text("utf-8") == waiting.Version):
            return
        tried.write_text(waiting.Version, "utf-8")
        manager.apply_updates_and_restart_with_args(waiting, arguments)
    except Exception as error:
        _log.warning("update: could not be installed at the start (%s)", type(error).__name__)
