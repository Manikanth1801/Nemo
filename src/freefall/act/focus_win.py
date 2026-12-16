"""Give focus back to the app after a terminal prompt, and spot elevated targets.

Answering a prompt leaves the console in the foreground, where act/windows.py
refuses every key. The target is picked before the prompt opens and must still
be the same window afterwards, or nothing runs.
"""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from typing import Awaitable, Callable

from ..capture import exclude_win

CONSOLES = frozenset(
    {
        "windowsterminal.exe", "openconsole.exe", "conhost.exe", "cmd.exe", "powershell.exe", "pwsh.exe",
        "mintty.exe", "wezterm-gui.exe", "alacritty.exe",
    }
)  # fmt: skip

GW_HWNDNEXT = 2
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
ERROR_ACCESS_DENIED = 5
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION = 20
RESTORE_POLLS = 10
RESTORE_POLL_S = 0.05


class Win32Windows:
    def __init__(self) -> None:
        self._user32, self._kernel32, self._dwmapi, _ = exclude_win._libs()
        u, H = self._user32, wintypes.HWND
        u.GetWindow.argtypes = [H, wintypes.UINT]
        u.GetWindow.restype = H
        u.IsWindow.argtypes = [H]
        u.GetWindowTextLengthW.argtypes = [H]
        u.SetForegroundWindow.argtypes = [H]
        u.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        u.GetWindowThreadProcessId.restype = wintypes.DWORD
        self.exe = exclude_win.exe_of_window

    def foreground(self) -> int:
        return self._user32.GetForegroundWindow() or 0

    def pid(self, hwnd: int) -> int:
        return exclude_win._pid_of(hwnd)

    def usable(self, hwnd: int) -> bool:
        u = self._user32
        if not u.IsWindow(hwnd) or not u.IsWindowVisible(hwnd) or u.IsIconic(hwnd):
            return False
        cloaked = wintypes.DWORD()
        hr = self._dwmapi.DwmGetWindowAttribute(hwnd, exclude_win.DWMWA_CLOAKED, ctypes.byref(cloaked), 4)
        return not (hr == 0 and cloaked.value)

    def below(self, hwnd: int) -> list[int]:
        """Ordinary app windows under `hwnd` in z-order, most recently active first."""
        u, out = self._user32, []
        h = u.GetWindow(hwnd, GW_HWNDNEXT)
        while h:
            style = u.GetWindowLongW(h, exclude_win.GWL_EXSTYLE)
            if (
                self.usable(h)
                and u.GetWindowTextLengthW(h)
                and not style & (WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE)
            ):
                out.append(h)
            h = u.GetWindow(h, GW_HWNDNEXT)
        return out

    def activate(self, hwnd: int) -> None:
        u = self._user32
        if u.SetForegroundWindow(hwnd):
            return
        # The foreground lock: borrow the input state of the thread that owns the foreground.
        owner = u.GetWindowThreadProcessId(u.GetForegroundWindow(), None)
        me = self._kernel32.GetCurrentThreadId()
        if owner and owner != me and u.AttachThreadInput(me, owner, True):
            try:
                u.SetForegroundWindow(hwnd)
            finally:
                u.AttachThreadInput(me, owner, False)


@dataclass(frozen=True)
class Target:
    hwnd: int
    pid: int
    exe: str


class FocusReturn:
    def __init__(self, excluded: frozenset[str], out: Callable[[str], None], api=None) -> None:
        self.excluded = excluded
        self.out = out
        self.api = api or Win32Windows()

    def target(self) -> Target | None:
        api = self.api
        hwnd = api.foreground()
        exe = api.exe(hwnd) if hwnd else ""
        if exe in CONSOLES:
            console = api.pid(hwnd)
            hwnd = next((h for h in api.below(hwnd) if api.pid(h) != console), 0)
            exe = api.exe(hwnd) if hwnd else ""
        if exclude_win.is_excluded(exe, self.excluded):
            return None
        return Target(hwnd, api.pid(hwnd), exe)

    async def restore(self, t: Target | None) -> bool:
        api = self.api
        if t is None:
            self.out("no app window to give focus back to. Click the app you want Freefall to use, then run it again")
            return False

        def same() -> bool:
            return api.usable(t.hwnd) and api.pid(t.hwnd) == t.pid and api.exe(t.hwnd) == t.exe

        if not same():
            self.out(f"the {t.exe} window Freefall was working in was closed, minimized or replaced")
            return False
        if api.foreground() != t.hwnd:
            api.activate(t.hwnd)
            for _ in range(RESTORE_POLLS):
                await asyncio.sleep(RESTORE_POLL_S)
                if api.foreground() == t.hwnd:
                    break
        if api.foreground() != t.hwnd or not same():
            self.out(f"Windows would not give focus back to {t.exe}")
            return False
        return True

    def wrap(self, confirm: Callable[..., Awaitable[bool]]) -> Callable[..., Awaitable[bool]]:
        async def ask(cmd, verdict) -> bool:
            t = self.target()
            return await confirm(cmd, verdict) and await self.restore(t)

        return ask

    async def before_run(self) -> bool:
        """After the "Type 'live'" prompt. With no app window to pick, the run
        still starts and the per-event check refuses keys until one has focus."""
        t = self.target()
        if t is None:
            self.out("no app window found behind the terminal; keys are refused until an allowed app has focus")
            return True
        if not await self.restore(t):
            return False
        self.out(f"focus: {t.exe}")
        return True


def is_elevated(pid: int | None) -> bool:
    """Whether a process (None: this one) runs as administrator. A process we
    may not even query counts as elevated."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]  # fmt: skip
    if pid is None:
        process = kernel32.GetCurrentProcess()
    else:
        process = kernel32.OpenProcess(exclude_win.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not process:
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    token = wintypes.HANDLE()
    try:
        if not advapi32.OpenProcessToken(process, TOKEN_QUERY, ctypes.byref(token)):
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        value, size = wintypes.DWORD(), wintypes.DWORD()
        ok = advapi32.GetTokenInformation(token, TOKEN_ELEVATION, ctypes.byref(value), 4, ctypes.byref(size))
        return bool(ok and value.value)
    finally:
        if token:
            kernel32.CloseHandle(token)
        if pid is not None:
            kernel32.CloseHandle(process)
