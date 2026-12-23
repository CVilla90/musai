# The Windows app as one folder. `build.py` runs it; the release job runs that.
import os

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = os.path.dirname(SPECPATH)


def files(folder, *endings):
    """Every file of these kinds under `folder`, to the same place in the app."""
    found = []
    for place, _, names in os.walk(os.path.join(ROOT, folder)):
        for name in names:
            if name.endswith(endings) and "__pycache__" not in place:
                found.append((os.path.join(place, name), os.path.relpath(place, ROOT)))
    return found


a = Analysis(
    [os.path.join(ROOT, "installer", "start.py")], pathex=[ROOT],
    datas=[*files("musai/web/templates", ".html", ".css"), *files("musai/web/assets", ""), *files("docs/help", ".md"),
           *files("alembic", ".py"), *collect_data_files("tzdata")],
    hiddenimports=[*collect_submodules("musai"), "velopack", "keyring.backends.Windows", "sqlalchemy.dialects.sqlite",
                   "logging.config"],
    excludes=["tkinter", "pytest", "_pytest", "psycopg2", "IPython", "matplotlib"])
exe = EXE(PYZ(a.pure), a.scripts, exclude_binaries=True, name="MUSAI", console=False, upx=False,
          icon=os.path.join(ROOT, "musai", "web", "assets", "app-icon.ico"))
COLLECT(exe, a.binaries, a.datas, name="MUSAI", upx=False)
