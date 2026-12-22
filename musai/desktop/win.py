"""The few Windows calls the desktop app needs. Everything here is safe to call on any system:
outside Windows each one does nothing or answers "unknown", so the tests run anywhere."""

import ctypes
import os
import sys
from ctypes import wintypes
from pathlib import Path

WINDOWS = sys.platform == "win32"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "MUS+AI"
LAUNCHER = "MUS+AI.exe"  # the installer names it after the app's title
#: WebView2, the part of Windows that shows the app's pages. The same id on every computer.
_WEBVIEW2 = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
_BELOW_NORMAL = 0x4000
_CONTINUOUS, _SYSTEM_REQUIRED = 0x80000000, 0x1


def _kernel():
    return ctypes.WinDLL("kernel32", use_last_error=True)


class _MemoryStatus(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                *[(name, ctypes.c_ulonglong) for name in (
                    "ullTotalPhys", "ullAvailPhys", "ullTotalPageFile", "ullAvailPageFile",
                    "ullTotalVirtual", "ullAvailVirtual", "ullAvailExtendedVirtual")]]


def free_memory_mb() -> int | None:
    """Memory a new program could use right now, or None when Windows won't say."""
    if not WINDOWS:
        return None
    status = _MemoryStatus(dwLength=ctypes.sizeof(_MemoryStatus))
    return status.ullAvailPhys // 2**20 if _kernel().GlobalMemoryStatusEx(ctypes.byref(status)) else None


def keep_awake(on: bool) -> None:
    """Stop the computer from going to sleep on its own while work runs. The screen may still turn
    off, and closing the lid still sleeps it. Windows ties this to the calling thread."""
    if WINDOWS:
        kernel = _kernel()
        kernel.SetThreadExecutionState.argtypes = [ctypes.c_uint]
        kernel.SetThreadExecutionState(_CONTINUOUS | (_SYSTEM_REQUIRED if on else 0))


def lower_priority(pid: int) -> bool:
    """Let the professor's own programs go first. Programs this one starts inherit it."""
    if not WINDOWS or not pid:
        return False
    kernel = _kernel()
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x0200, False, pid)  # PROCESS_SET_INFORMATION
    if not handle:
        return False
    try:
        return bool(kernel.SetPriorityClass(handle, _BELOW_NORMAL))
    finally:
        kernel.CloseHandle(handle)


class _Process(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260)]


def children(name: str) -> list[int]:
    """The programs called `name` that this one started."""
    if not WINDOWS:
        return []
    kernel, found = _kernel(), []
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for call in (kernel.Process32FirstW, kernel.Process32NextW):
        call.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Process)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    snapshot = kernel.CreateToolhelp32Snapshot(0x2, 0)
    if snapshot in (None, ctypes.c_void_p(-1).value):
        return []
    try:
        entry = _Process(dwSize=ctypes.sizeof(_Process))
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            if entry.th32ParentProcessID == os.getpid() and entry.szExeFile.lower() == name.lower():
                found.append(entry.th32ProcessID)
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    return found


def lower_children(name: str) -> int:
    """Lower the priority of every program called `name` this one started. Returns how many."""
    return sum(lower_priority(pid) for pid in children(name))


class SingleInstance:
    """One MUS+AI per Windows session: the one that holds the lock. A second start asks it to show its
    window. One that is closing doesn't answer, so the second start waits for the lock and opens."""

    def __init__(self, name: str = "MUSAI-desktop"):
        self.first, self._ask, self._shown, self._lock = True, None, None, None
        if WINDOWS:
            self._kernel = kernel = _kernel()
            for create in (kernel.CreateEventW, kernel.CreateMutexW):
                create.restype = wintypes.HANDLE
            kernel.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
            kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
            kernel.SetEvent.argtypes = kernel.CloseHandle.argtypes = kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
            kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            self._ask = kernel.CreateEventW(None, False, False, f"Local\\{name}")
            self._shown = kernel.CreateEventW(None, False, False, f"Local\\{name}-shown")
            # Windows frees the lock when the program that has it ends, however it ends.
            self._lock = kernel.CreateMutexW(None, False, f"Local\\{name}-lock")
            self.first = self._take_lock(0)

    def _wait(self, handle, seconds: float) -> int:
        return self._kernel.WaitForSingleObject(handle, int(seconds * 1000))

    def _take_lock(self, seconds: float) -> bool:
        return self._wait(self._lock, seconds) in (0, 0x80)  # free, or left behind by a program that ended

    def show_the_other(self, seconds: float = 30) -> bool:
        """Ask the open MUS+AI to show its window. False when it ended instead: now this is the only one.
        It answers late when it is still opening."""
        ctypes.WinDLL("user32").AllowSetForegroundWindow(-1)  # only the program just clicked may pass this on
        self._wait(self._shown, 0)  # an answer nobody waited for
        for _ in range(int(seconds * 4)):
            self._kernel.SetEvent(self._ask)
            if self._wait(self._shown, 0.15) == 0:
                return True
            if self._take_lock(0.1):
                self.first = True
                self._wait(self._ask, 0)  # its own question
                return False
        return True

    def asked_to_show(self, seconds: float) -> bool:
        """Wait up to `seconds` for a second start. Answer it with `shown`."""
        return bool(self._ask) and self._wait(self._ask, seconds) == 0

    def shown(self) -> None:
        self._kernel.SetEvent(self._shown)

    def close(self) -> None:
        if self._lock and self.first:
            self._kernel.ReleaseMutex(self._lock)
        for handle in filter(None, (self._ask, self._shown, self._lock)):
            self._kernel.CloseHandle(handle)
        self._ask = self._shown = self._lock = None


def end_program() -> None:
    """End this program at once, without the goodbyes of its libraries: even `os._exit` waits two seconds for .NET's."""
    if WINDOWS:
        kernel = _kernel()
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel.TerminateProcess(kernel.GetCurrentProcess(), 0)
    os._exit(0)


def bring_forward(window: int) -> None:
    """Show a window over the others. A maximized one stays maximized."""
    if WINDOWS:
        user = ctypes.WinDLL("user32")
        user.IsIconic.argtypes = user.SetForegroundWindow.argtypes = [wintypes.HWND]
        user.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user.ShowWindow(window, 9 if user.IsIconic(window) else 5)  # SW_RESTORE, SW_SHOW
        user.SetForegroundWindow(window)


def _registry():
    import winreg

    return winreg


def startup_command() -> str | None:
    """What Windows should run at sign-in, or None when this is not an installed app."""
    if not (WINDOWS and getattr(sys, "frozen", False)):
        return None
    program = Path(sys.executable)
    # The installer keeps a launcher with the app's title one folder up, and that one survives updates.
    launcher = program.parent.parent / LAUNCHER
    return f'"{launcher if launcher.is_file() else program}" --background'


def starts_with_windows() -> bool:
    if not WINDOWS:
        return False
    winreg = _registry()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return bool(winreg.QueryValueEx(key, RUN_NAME)[0])
    except OSError:
        return False


def start_with_windows(on: bool) -> bool:
    """Turn it on or off. Returns whether it is on now."""
    command = startup_command()
    if WINDOWS and (command or not on):
        winreg = _registry()
        try:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                if on:
                    winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, command)
                else:
                    winreg.DeleteValue(key, RUN_NAME)
        except OSError:  # it was not there, or a policy forbids it; the answer below says which
            pass
    return starts_with_windows()


def webview2_version() -> str | None:
    if not WINDOWS:
        return None
    winreg = _registry()
    for root, folder in ((winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\WOW6432Node\\"), (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\"),
                         (winreg.HKEY_CURRENT_USER, "Software\\")):
        try:
            with winreg.OpenKey(root, folder + _WEBVIEW2) as key:
                version = winreg.QueryValueEx(key, "pv")[0]
        except OSError:
            continue
        if version and version != "0.0.0.0":
            return version
    return None


def _in_window_units(left: int, top: int, right: int, bottom: int, dpi: int) -> tuple[int, int, int, int]:
    scale = (dpi or 96) / 96
    return tuple(int(value / scale) for value in (left, top, right - left, bottom - top))


def desk() -> tuple[int, int, int, int] | None:
    """The main screen without the taskbar: left, top, width, height.

    In the units the window library takes. It multiplies them by the screen's zoom (125% or 150% on
    most laptops), so the numbers Windows gives are divided by it first."""
    if not WINDOWS:
        return None
    area, user = wintypes.RECT(), ctypes.WinDLL("user32")
    if not user.SystemParametersInfoW(0x30, 0, ctypes.byref(area), 0):  # SPI_GETWORKAREA
        return None
    try:
        dpi = user.GetDpiForSystem()
    except AttributeError:  # Windows 10 before 1607
        dpi = 96
    return _in_window_units(area.left, area.top, area.right, area.bottom, dpi)


def message(text: str) -> None:
    """A plain Windows message, for problems that stop the app before it has a window."""
    if WINDOWS:
        ctypes.windll.user32.MessageBoxW(None, text, "MUS+AI", 0x40)
    else:
        print(text)


def open_folder(folder: Path) -> None:
    if WINDOWS:
        os.startfile(folder)  # noqa: S606  (a folder of our own, never a file or an address)
