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


def own_ai(connect: bool, stay: bool) -> dict:
    """The professor's own AI, from the program Claude starts to this app, through the real Credential Manager. Nobody is
    signed in to the trial, so the right answer is no. `stay`: leave one open, as Claude would, while the app updates."""
    import subprocess

    from musai.own_ai import catalog, door

    connected = door.turn_on("selftest@example.com") if connect else door._door is not None
    helper = subprocess.Popen(door.program(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              env={**os.environ, "MUSAI_KEYS": "MUS+AI selftest"}, creationflags=subprocess.CREATE_NO_WINDOW)
    stop = threading.Timer(60, helper.kill)
    stop.daemon = True
    stop.start()

    def ask(number: int, method: str, **params):
        helper.stdin.write(json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params}).encode() + b"\n")
        helper.stdin.flush()
        return json.loads(helper.stdout.readline())["result"]

    ask(1, "initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "selftest", "version": "1"})
    helper.stdin.write(b'{"jsonrpc": "2.0", "method": "notifications/initialized"}\n')
    tools, said = len(ask(2, "tools/list")["tools"]), ask(3, "tools/call", name="list_groups", arguments={})["content"][0]["text"]
    stop.cancel()
    if not stay:
        helper.stdin.close()
        helper.wait(10)
    return {"ok": connected and tools == len(catalog.TOOLS) and said == door.SIGNED_OUT, "connected": connected, "tools": tools, "said": said[:120]}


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
            # After the update it must still be connected, without the professor doing anything.
            seen["own_ai"] = own_ai(connect=result.name != "updated.json", stay=bool(argument("--update-from")))
            seen["ok"] = bool(seen["own_ai"]["ok"] and seen["page"]["heading"] and seen["page"]["fonts"] and seen["locked"] == 403 and seen["vault"]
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
