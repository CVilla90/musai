"""`MUSAI.exe --selftest RESULT.json`: does the installed app work on this computer?

The release job runs it on clean Windows machines. It keeps its own data folder and its own names in
Credential Manager, so it never sees a professor's. With `--update-from ADDRESS --release LINE` it
then updates itself and writes a second result, as the new version.
"""

import json
import os
import sys
import threading
import time
from pathlib import Path

STARTED = time.monotonic()


def argument(name: str) -> str:
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv[:-1] else ""


def wanted() -> bool:
    """Called before anything of MUS+AI is imported."""
    if not argument("--selftest"):
        return False
    os.environ["MUSAI_DATA_DIR"] = str(Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "MUSAI-selftest")
    return True


def run() -> int:
    from musai.desktop import checkup, keys, updates, window
    from musai.desktop.win import SingleInstance
    from musai.version import VERSION

    keys.SERVICE = "MUS+AI selftest"
    app = window.App(SingleInstance("MUSAI-selftest"))
    result = Path(argument("--selftest"))
    seen = {"version": VERSION, "installed": updates.installed()}

    def watch():
        try:
            until = time.monotonic() + 120
            while time.monotonic() < until and not (app.server and (app.main.get_current_url() or "").startswith("http")):
                time.sleep(.2)
            app.main.events.loaded.wait(60)
            seen["seconds"] = round(time.monotonic() - STARTED, 1)
            time.sleep(1.5)
            seen["page"] = app.main.evaluate_js(
                "({title: document.title, heading: (document.querySelector('h1')||{}).innerText, fonts: document.fonts.size,"
                " styled: getComputedStyle(document.querySelector('.gbtn')).borderRadius})")
            import httpx

            seen["locked"] = httpx.get(app.server.address + "/").status_code
            seen["vault"] = bool(keys.read(keys.VAULT))
            for name in ("browser", "internet", "disk"):
                answer = getattr(checkup, name)(*([["virtual3.uach.mx"]] if name == "internet" else []))
                seen[name] = {key: str(value)[:200] for key, value in answer.items()}
            from musai.assistant import help as guide

            seen["help"] = len(guide.index())
            seen["ok"] = bool(seen["page"]["heading"] and seen["page"]["fonts"] and seen["locked"] == 403 and seen["vault"]
                              and seen["help"] and answer.get("ok") and seen["browser"].get("ok") == "True")
        except Exception as error:
            import traceback

            seen.update(ok=False, error=f"{type(error).__name__}: {error}"[:400], where=traceback.format_exc()[-700:])
        again = argument("--update-from")
        if again:
            seen["update"] = updates.look(argument("--release"), again)
            log = Path(os.environ["MUSAI_DATA_DIR"]) / "logs" / "musai.log"
            seen["log"] = [line[24:300] for line in log.read_text("utf-8").splitlines() if "update" in line][-4:]
        result.write_text(json.dumps(seen, ensure_ascii=False, indent=1), "utf-8")
        if again and updates.restart(["--selftest", str(result.with_name("updated.json"))]):
            pass
        elif not again:
            keys.forget_all()
        app.quit()

    threading.Thread(target=watch, daemon=True).start()
    app.run()
    return 0
