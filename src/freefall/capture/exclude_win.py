"""Keep the windows of sensitive apps out of Windows screen capture and input.

mss grabs the composited desktop, so there is no ScreenCaptureKit-style content
filter. Instead every frame is masked before it leaves the capture backend:
top-level windows are painted bottom to top, black for an excluded app and
clear for an opaque window of any other app. Anything doubtful stays black: a
process whose name cannot be read, a layered or shaped window on top of an
excluded one, the rounded corners of the window on top.
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from dataclasses import dataclass
from typing import Iterable, Sequence

from PIL import Image

from .._win32 import ensure_dpi_aware

# Executable names, lowercase. Always excluded on Windows; --exclude-app and
# exclude_bundle_ids add to this list and nothing removes from it.
DEFAULT_EXCLUDED = frozenset(
    {
        # mail, chat, meetings
        "outlook.exe", "olk.exe", "hxoutlook.exe", "thunderbird.exe",
        "teams.exe", "ms-teams.exe", "slack.exe", "zoom.exe", "webex.exe", "ciscocollabhost.exe",
        "whatsapp.exe", "whatsapp.root.exe", "telegram.exe", "signal.exe", "discord.exe",
        # browsers: Jira, AWS, Bitbucket, Okta and every other work web app
        "chrome.exe", "msedge.exe", "msedgewebview2.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe",
        "arc.exe", "iexplore.exe",
        # code, terminals, remote access, databases
        "code.exe", "code - insiders.exe", "cursor.exe", "claude.exe", "devenv.exe", "rider64.exe", "idea64.exe",
        "pycharm64.exe", "webstorm64.exe", "datagrip64.exe", "notepad++.exe", "sublime_text.exe",
        "windowsterminal.exe", "openconsole.exe", "conhost.exe", "cmd.exe", "powershell.exe", "powershell_ise.exe",
        "pwsh.exe", "mintty.exe", "wezterm-gui.exe", "alacritty.exe", "putty.exe", "winscp.exe", "mstsc.exe",
        "msrdc.exe", "ssms.exe", "pgadmin4.exe", "dbeaver.exe", "postman.exe", "docker desktop.exe", "hermes.exe",
        # documents
        "winword.exe", "excel.exe", "powerpnt.exe", "onenote.exe", "onenoteim.exe", "msaccess.exe",
        "acrobat.exe", "acrord32.exe", "obsidian.exe", "notion.exe", "onedrive.exe",
        # passwords, identity, VPN
        "keepass.exe", "keepassxc.exe", "1password.exe", "bitwarden.exe", "lastpass.exe", "okta verify.exe",
        "credentialuibroker.exe", "aws vpn client.exe", "awsvpnclient.exe", "pangpa.exe", "vpnui.exe", "csc_ui.exe", "openvpn-gui.exe",
        # shell surfaces that show file names, window titles, previews, notifications, clipboard history
        "explorer.exe", "shellexperiencehost.exe", "shellhost.exe", "searchhost.exe", "searchapp.exe",
        "startmenuexperiencehost.exe", "textinputhost.exe", "widgets.exe", "phoneexperiencehost.exe",
    }
)  # fmt: skip

# Windows 11 draws rounded corners and a thin border; what is behind them shows through.
EDGE_INSET = 12

GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
WS_EX_NOREDIRECTIONBITMAP = 0x00200000
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
GA_ROOT = 2

Rect = tuple[int, int, int, int]  # left, top, right, bottom in virtual-screen pixels


@dataclass(frozen=True)
class Window:
    exe: str  # lowercase file name, "" when it could not be read
    outer: Rect  # everything the window may draw on
    inner: Rect  # what it reliably covers
    opaque: bool


def excluded_names(extra: Iterable[str] | None = None) -> frozenset[str]:
    names = set(DEFAULT_EXCLUDED)
    for raw in extra or ():
        name = raw.strip().lower()
        if name:
            names.add(name if name.endswith(".exe") else name + ".exe")
    return frozenset(names)


def is_excluded(exe: str, excluded: frozenset[str]) -> bool:
    return not exe or exe in excluded


def mask_for(
    windows: Sequence[Window], excluded: frozenset[str], left: int, top: int, width: int, height: int
) -> Image.Image:
    """An L image of the display: 255 where pixels must be blacked out.

    `windows` is in z-order, topmost first."""
    mask = Image.new("L", (width, height), 0)

    def paint(rect: Rect, value: int) -> None:
        box = (max(rect[0] - left, 0), max(rect[1] - top, 0), min(rect[2] - left, width), min(rect[3] - top, height))
        if box[0] < box[2] and box[1] < box[3]:
            mask.paste(value, box)

    for win in reversed(windows):
        if is_excluded(win.exe, excluded):
            paint(win.outer, 255)
        elif win.opaque:
            paint(win.inner, 0)
    return mask


_api = None


def _libs():
    global _api
    if _api is None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        dwmapi = ctypes.WinDLL("dwmapi")
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        H = wintypes.HWND
        user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
        user32.EnumChildWindows.argtypes = [H, enum_proc, wintypes.LPARAM]
        user32.IsWindowVisible.argtypes = [H]
        user32.IsIconic.argtypes = [H]
        user32.GetWindowRect.argtypes = [H, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowLongW.argtypes = [H, ctypes.c_int]
        user32.GetWindowRgnBox.argtypes = [H, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowThreadProcessId.argtypes = [H, ctypes.POINTER(wintypes.DWORD)]
        user32.GetForegroundWindow.restype = H
        user32.WindowFromPoint.argtypes = [wintypes.POINT]
        user32.WindowFromPoint.restype = H
        user32.GetAncestor.argtypes = [H, wintypes.UINT]
        user32.GetAncestor.restype = H
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
        ]  # fmt: skip
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        dwmapi.DwmGetWindowAttribute.argtypes = [H, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        _api = user32, kernel32, dwmapi, enum_proc
    return _api


def _pid_of(hwnd) -> int:
    pid = wintypes.DWORD()
    _libs()[0].GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _exe_of_pid(pid: int) -> str:
    kernel32 = _libs()[1]
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return ""
        return os.path.basename(buf.value).lower()
    finally:
        kernel32.CloseHandle(handle)


def exe_of_window(hwnd) -> str:
    """Executable that owns a top-level window. A UWP frame belongs to
    ApplicationFrameHost, so the app is the process of a child window."""
    if not hwnd:
        return ""
    user32, *_, enum_proc = _libs()
    pid = _pid_of(hwnd)
    exe = _exe_of_pid(pid)
    if exe != "applicationframehost.exe":
        return exe
    hosted: list[int] = []

    def child(h, _):
        other = _pid_of(h)
        if other != pid:
            hosted.append(other)
            return False
        return True

    user32.EnumChildWindows(hwnd, enum_proc(child), 0)
    return _exe_of_pid(hosted[0]) if hosted else ""


def list_windows() -> list[Window]:
    """Visible top-level windows, topmost first."""
    ensure_dpi_aware()
    user32, _, dwmapi, enum_proc = _libs()
    found: list[Window] = []

    def visit(hwnd, _):
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        cloaked = wintypes.DWORD()
        if dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), 4) == 0 and cloaked.value:
            return True
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        outer = (rect.left, rect.top, rect.right, rect.bottom)
        if outer[0] >= outer[2] or outer[1] >= outer[3]:
            return True
        frame = wintypes.RECT()
        has_frame = (
            dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(frame), ctypes.sizeof(frame))
            == 0
        )
        r = frame if has_frame else rect
        inner = (r.left + EDGE_INSET, r.top + EDGE_INSET, r.right - EDGE_INSET, r.bottom - EDGE_INSET)
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        shaped = user32.GetWindowRgnBox(hwnd, ctypes.byref(wintypes.RECT())) != 0
        opaque = not shaped and not style & (WS_EX_TRANSPARENT | WS_EX_LAYERED | WS_EX_NOREDIRECTIONBITMAP)
        found.append(Window(exe_of_window(hwnd), outer, inner, opaque))
        return True

    if not user32.EnumWindows(enum_proc(visit), 0):
        raise OSError(ctypes.get_last_error(), "EnumWindows failed")
    return found


def exe_at_point(x: float, y: float) -> str:
    ensure_dpi_aware()
    user32 = _libs()[0]
    hwnd = user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
    return exe_of_window(user32.GetAncestor(hwnd, GA_ROOT)) if hwnd else ""


def foreground_exe() -> str:
    return exe_of_window(_libs()[0].GetForegroundWindow())
