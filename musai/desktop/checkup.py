"""The first-start checkup: can this computer do what MUS+AI needs? One small check per question,
each answering `{"ok": bool, …}` so the page can say what is wrong in plain words."""

import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor

from musai import paths

DISK_FREE_MB = 1000
BROWSERS = paths.DATA / "browsers"
BROWSER_DOWNLOAD = "browser_download"


def browser() -> dict:
    """Start the browser Moodle work uses, type in a page and close it."""
    from playwright.sync_api import Error, sync_playwright

    from musai.automation._loop import ensure_subprocess_capable_loop

    ensure_subprocess_capable_loop()
    try:
        with sync_playwright() as playwright:
            opened = playwright.chromium.launch(headless=True)
            try:
                page = opened.new_page()
                page.set_content("<input id='a'>")
                page.fill("#a", "MUS+AI")
                works = page.input_value("#a") == "MUS+AI"
                edge = "Edg/" in page.evaluate("navigator.userAgent")
                return {"ok": works, "edge": edge, "version": opened.version.split(".")[0]}
            finally:
                opened.close()
    except (Error, OSError):
        return {"ok": False}


def _answers(address: str) -> bool:
    import httpx

    try:
        return httpx.get(address, timeout=15, follow_redirects=True).status_code < 500
    except httpx.HTTPError:
        return False


def internet(hosts: list[str]) -> dict:
    """Which of these Moodle spaces answer. Their front pages only; nothing is signed in."""
    hosts = hosts[:4]
    with ThreadPoolExecutor(4) as pool:
        answers = dict(zip(hosts, pool.map(lambda host: _answers(f"https://{host}/"), hosts)))
    silent = [host for host in hosts if not answers[host]]
    return {"ok": not silent, "silent": silent, "all": bool(hosts) and len(silent) == len(hosts)}


def disk() -> dict:
    free = shutil.disk_usage(paths.DATA).free // 2**20
    return {"ok": free >= DISK_FREE_MB, "free_gb": round(free / 1024, 1)}


def download_browser(_job_id: int) -> dict:
    """Playwright's own browser, for a computer whose Edge can't be driven. About 120 MB."""
    from playwright._impl._driver import compute_driver_executable, get_driver_env

    program = compute_driver_executable()
    done = subprocess.run([*program, "install", "chromium", "--only-shell"], env=get_driver_env(), capture_output=True,
                          timeout=900, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if done.returncode == 0 and browser()["ok"]:
        return {"ok": True}
    return {"ok": False, "error": "The browser could not be downloaded. Check your connection and try again."}


def use_own_folder() -> None:
    """Keep that browser with the app's data, not inside the program that updates replace."""
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(BROWSERS)
