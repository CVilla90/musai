"""Build the installer: `python installer/build.py 0.1.0 releases/this`.

Needs `pip install --require-hashes -r installer/locked.txt` and the `vpk` tool, on Windows. Releases
already in the folder are used to make the small update from them. `--program-only` stops before the
installer. Prints the line for Admin, Settings.
"""

import hashlib
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = ROOT / "musai" / "version.py"
#: Nothing of the kind may ever travel inside the program.
PRIVATE = re.compile(r"(^|/)\.env|\.(db|sqlite3?|mbz|pem|key|xlsx|csv)$|(^|/)(private|scratchpad|uploads|backups|screenshots)/", re.I)


def build_program(version: str) -> Path:
    from PIL import Image

    (ROOT / "build").mkdir(exist_ok=True)
    Image.open(ROOT / "musai/web/assets/app-icon-512.png").save(
        ROOT / "build/musai.ico", sizes=[(size, size) for size in (16, 24, 32, 48, 64, 128, 256)])
    original = VERSION_FILE.read_bytes()
    stamped, count = re.subn(rb'^VERSION = "[^"]*"', b'VERSION = "%s"' % version.encode(), original, flags=re.M)
    assert count == 1
    try:
        VERSION_FILE.write_bytes(stamped)
        subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--log-level", "WARN",
                        "--distpath", "dist", "--workpath", "build", "installer/musai.spec"], cwd=ROOT, check=True)
    finally:
        VERSION_FILE.write_bytes(original)
    program = ROOT / "dist" / "MUSAI"
    private = [name for name in (file.relative_to(program).as_posix() for file in program.rglob("*")) if PRIVATE.search(name)
               and name != "_internal/certifi/cacert.pem"]  # the public list of web authorities
    if private:
        raise SystemExit(f"These files must not be in the app: {private[:10]}")
    return program


def main() -> None:
    version, out = sys.argv[1], Path(sys.argv[2]).resolve()
    if not re.fullmatch(r"\d+\.\d+\.\d+(-[0-9A-Za-z.]+)?", version):
        raise SystemExit(f"Not a version: {version}")
    program = build_program(version)
    if "--program-only" in sys.argv:
        return
    out.mkdir(parents=True, exist_ok=True)
    subprocess.run(["vpk", "pack", "--packId", "MUSAI", "--packVersion", version, "--packDir", str(program),
                    "--mainExe", "MUSAI.exe", "--packTitle", "MUS+AI", "--packAuthors", "MUS+AI", "--icon", str(ROOT / "build/musai.ico"),
                    "--framework", "webview2", "--shortcuts", "StartMenuRoot", "--outputDir", str(out)], cwd=ROOT, check=True)
    line = f"{version} {hashlib.sha256((out / 'releases.win.json').read_bytes()).hexdigest()}"
    (out / "line.txt").write_text(line, "utf-8")
    print(line)


if __name__ == "__main__":
    main()
