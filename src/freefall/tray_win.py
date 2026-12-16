"""Freefall in the Windows notification area, with two global hotkeys.

Ctrl+Alt+F      type a request
Ctrl+Alt+V      hold to talk, let go to send

It only starts `freefall run` in a console window, so dry-run stays the default
and the safety gate, the "type live" prompt and Esc twice are the CLI's own.

    python -m freefall.tray_win
"""

from __future__ import annotations

import ctypes
import subprocess
import sys
import tempfile
import threading
import time
import wave
from ctypes import wintypes
from pathlib import Path

MOD_ALT, MOD_CONTROL, MOD_NOREPEAT = 0x0001, 0x0002, 0x4000
WM_HOTKEY = 0x0312
VK_TALK = ord("V")
HOTKEY_TYPE, HOTKEY_TALK = 1, 2
HOTKEYS = {
    HOTKEY_TYPE: (MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord("F"), "Ctrl+Alt+F"),
    HOTKEY_TALK: (MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_TALK, "Ctrl+Alt+V"),
}
RATE = 16000
MAX_TALK_S = 60


def run_args(*, demo: bool, live: bool, text: str | None = None, voice_file: str | None = None) -> list[str]:
    """Arguments for `freefall run`. Never --yes-live or --no-confirm."""
    args = ["run", "--live" if live and not demo else "--dry-run"]
    if demo:
        args += ["--provider", "fake:demo", "--decider", "local"]
    if voice_file:
        args += ["--voice-file", voice_file]
    else:
        # One token, so text that starts with a dash can never be read as a flag.
        args.append(f"--text={text}")
    return args


def console_main(argv: list[str]) -> int:
    """Runs inside the new console: the CLI, then wait so the output can be read."""
    from freefall.cli import main as cli_main

    code = 1
    try:
        code = cli_main(argv) or 0
    except SystemExit as exc:
        if exc.code:
            print(exc.code)
    except Exception:
        import traceback

        traceback.print_exc()
    finally:
        if "--voice-file" in argv:
            Path(argv[argv.index("--voice-file") + 1]).unlink(missing_ok=True)
    try:
        input("\nPress Enter to close.")
    except (EOFError, KeyboardInterrupt):
        pass
    return code


def spawn(args: list[str]) -> subprocess.Popen:
    python = Path(sys.executable).with_name("python.exe")
    return subprocess.Popen(
        [str(python), "-m", "freefall.tray_win", "--console", *args], creationflags=subprocess.CREATE_NEW_CONSOLE
    )


def ask_text(title: str) -> str | None:
    import tkinter
    from tkinter import simpledialog

    root = tkinter.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        text = simpledialog.askstring(title, "What should Freefall do?", parent=root)
    finally:
        root.destroy()
    return text.strip() if text and text.strip() else None


def record_while(held, path: str) -> float:
    """Record the default microphone to a WAV file while `held()` is true. Returns seconds."""
    import sounddevice

    frames = 0
    with wave.open(path, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        with sounddevice.RawInputStream(samplerate=RATE, channels=1, dtype="int16") as stream:
            start = time.monotonic()
            while held() and time.monotonic() - start < MAX_TALK_S:
                data, _ = stream.read(RATE // 20)
                out.writeframes(bytes(data))
                frames += RATE // 20
    return frames / RATE


class App:
    def __init__(self) -> None:
        self.demo = True
        self.live_next = False
        self.icon = None
        self.busy = threading.Lock()

    def title(self) -> str:
        return "Freefall (LIVE for the next request)" if self.live_next and not self.demo else "Freefall (dry-run)"

    def launch(self, **kw) -> None:
        live, self.live_next = self.live_next, False  # live is good for one request
        spawn(run_args(demo=self.demo, live=live, **kw))
        self.refresh()

    def type_request(self) -> None:
        if not self.busy.acquire(blocking=False):
            return
        try:
            if text := ask_text(self.title()):
                self.launch(text=text)
        except Exception as exc:
            self.notify(f"Could not start: {exc}")
        finally:
            self.busy.release()

    def talk(self) -> None:
        if not self.busy.acquire(blocking=False):
            return
        fd, path = tempfile.mkstemp(prefix="freefall-ptt-", suffix=".wav")
        import os

        os.close(fd)
        keep = False
        try:
            key = ctypes.WinDLL("user32").GetAsyncKeyState
            self.notify("Listening. Let go of V to send.")
            seconds = record_while(lambda: key(VK_TALK) & 0x8000, path)
            if seconds < 0.4:
                self.notify("Too short. Hold Ctrl+Alt+V while you speak.")
                return
            self.launch(voice_file=path)
            keep = True  # the console process deletes it
        except Exception as exc:
            self.notify(f"Microphone unavailable: {exc}")
        finally:
            if not keep:
                Path(path).unlink(missing_ok=True)
            self.busy.release()

    def notify(self, message: str) -> None:
        if self.icon is not None:
            self.icon.notify(message, "Freefall")

    def refresh(self) -> None:
        if self.icon is not None:
            self.icon.title = self.title()
            self.icon.icon = make_icon(self.live_next and not self.demo)
            self.icon.update_menu()

    def hotkey_loop(self) -> None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        for ident, (mods, vk, label) in HOTKEYS.items():
            if not user32.RegisterHotKey(None, ident, mods, vk):
                time.sleep(1)  # let the icon appear, or the notice is lost
                self.notify(f"{label} is taken by another program. Use the tray menu.")
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_HOTKEY:
                target = self.type_request if msg.wParam == HOTKEY_TYPE else self.talk
                threading.Thread(target=target, daemon=True).start()

    def run(self) -> None:
        import pystray
        from pystray import MenuItem as Item

        def toggle_demo(*_):
            self.demo = not self.demo
            self.live_next = False
            self.refresh()

        def toggle_live(*_):
            self.live_next = not self.live_next
            self.refresh()

        menu = pystray.Menu(
            Item(
                "Ask...  (Ctrl+Alt+F)",
                lambda *_: threading.Thread(target=self.type_request, daemon=True).start(),
                default=True,
            ),
            Item("Demo model (offline, no key)", toggle_demo, checked=lambda _: self.demo),
            Item(
                "Live for the next request (moves your mouse)",
                toggle_live,
                checked=lambda _: self.live_next,
                enabled=lambda _: not self.demo,
            ),
            Item("Check setup", lambda *_: spawn(["doctor"])),
            Item("Quit", lambda icon, _: icon.stop()),
        )
        self.icon = pystray.Icon("freefall", make_icon(False), self.title(), menu)
        threading.Thread(target=self.hotkey_loop, daemon=True).start()
        self.icon.run()


def make_icon(live: bool):
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((2, 2, 62, 62), fill=(214, 60, 50) if live else (46, 110, 230))
    draw.polygon([(20, 14), (20, 48), (29, 39), (37, 52), (44, 48), (36, 35), (48, 34)], fill="white")
    return img


def main() -> int:
    if sys.platform != "win32":
        print("The tray app is for Windows.")
        return 2
    if sys.argv[1:2] == ["--console"]:
        return console_main(sys.argv[2:])
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    mutex = kernel32.CreateMutexW(None, False, "Local\\FreefallTray")
    if mutex and ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        return 0
    App().run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
