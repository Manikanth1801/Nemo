"""Freefall in the Windows notification area, with three global hotkeys.

Ctrl+Alt+F      type a request
Ctrl+Alt+V      hold to talk, let go to send
Ctrl+Alt+L      realtime voice conversation (Gemini Live), Esc twice to end

It only starts `freefall run` or `freefall.live_win` in a console window, so dry-run
stays the default and the safety gate, the "type live" prompt and Esc twice are theirs.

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
HOTKEY_TYPE, HOTKEY_TALK, HOTKEY_LIVE = 1, 2, 3
HOTKEYS = {
    HOTKEY_LIVE: (MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord("L"), "Ctrl+Alt+L"),
    HOTKEY_TYPE: (MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord("F"), "Ctrl+Alt+F"),
    HOTKEY_TALK: (MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_TALK, "Ctrl+Alt+V"),
}
RATE = 16000
MAX_TALK_S = 60

# Menu label and --provider override. "default" is whatever ~/.config/freefall/config.toml says.
MODELS = {
    "default": ("My configured model (Gemini)", None),
    "claude": ("Claude Haiku (Claude Code login)", "claude-code:haiku"),
    "demo": ("Demo model (offline, no key)", None),
}


def claude_available() -> bool:
    from freefall.config import Config
    from freefall.providers.claude_code import find_claude

    try:
        return bool(find_claude(Config()))
    except Exception:
        return False


def choice_file() -> Path:
    return Path.home() / ".freefall" / "tray-model"


def saved_model() -> str:
    try:
        saved = choice_file().read_text(encoding="utf-8").strip()
    except OSError:
        saved = ""
    if saved in MODELS:
        return saved
    return "default" if (Path.home() / ".config" / "freefall" / "config.toml").exists() else "demo"


def run_args(
    *, demo: bool, live: bool, text: str | None = None, voice_file: str | None = None, provider: str | None = None
) -> list[str]:
    """Arguments for `freefall run`. Never --yes-live or --no-confirm."""
    args = ["run", "--live" if live and not demo else "--dry-run"]
    if demo:
        args += ["--provider", "fake:demo", "--decider", "local"]
    elif provider:
        args += ["--provider", provider]
    if voice_file:
        args += ["--voice-file", voice_file]
    else:
        # One token, so text that starts with a dash can never be read as a flag.
        args.append(f"--text={text}")
    return args


def console_main(argv: list[str]) -> int:
    """Runs inside the new console: the CLI, then wait so the output can be read."""
    if argv[:1] == ["live-voice"]:
        from freefall.live_win import main as entry

        argv = argv[1:]
    else:
        from freefall.cli import main as entry

    code = 1
    try:
        code = entry(argv) or 0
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
        self.model = saved_model()
        self.live_next = False
        self.voice = None
        self.icon = None
        self.busy = threading.Lock()

    @property
    def demo(self) -> bool:
        return self.model == "demo"

    @demo.setter
    def demo(self, on: bool) -> None:
        self.model = "demo" if on else "default"

    def choose(self, model: str) -> None:
        self.model, self.live_next = model, False
        try:
            choice_file().parent.mkdir(parents=True, exist_ok=True)
            choice_file().write_text(model, encoding="utf-8")
        except OSError as exc:
            self.notify(f"Could not remember the model: {exc}")
        self.refresh()

    def live_voice(self) -> None:
        if self.voice is not None and self.voice.poll() is None:
            return self.notify("A voice session is already open.")
        if self.demo:
            return self.notify("Demo is offline. Pick another model in the menu to talk live.")
        live, self.live_next = self.live_next, False
        self.voice = spawn(["live-voice", "--live"] if live else ["live-voice"])
        self.refresh()

    def title(self) -> str:
        return "Freefall (LIVE for the next request)" if self.live_next else "Freefall (dry-run)"

    def launch(self, **kw) -> None:
        live, self.live_next = self.live_next, False  # live is good for one request
        spawn(run_args(demo=self.demo, live=live, provider=MODELS[self.model][1], **kw))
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
            self.icon.icon = make_icon(self.live_next)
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
                targets = {HOTKEY_TYPE: self.type_request, HOTKEY_TALK: self.talk, HOTKEY_LIVE: self.live_voice}
                target = targets[msg.wParam]
                threading.Thread(target=target, daemon=True).start()

    def run(self) -> None:
        import pystray
        from pystray import MenuItem as Item

        def model_item(key):
            return Item(
                MODELS[key][0],
                lambda *_: self.choose(key),
                checked=lambda _: self.model == key,
                radio=True,
                visible=key != "claude" or claude_available(),
            )

        def toggle_live(*_):
            self.live_next = not self.live_next
            self.refresh()

        menu = pystray.Menu(
            Item(
                "Ask...  (Ctrl+Alt+F)",
                lambda *_: threading.Thread(target=self.type_request, daemon=True).start(),
                default=True,
            ),
            Item("Talk live, Gemini  (Ctrl+Alt+L)", lambda *_: self.live_voice()),
            Item("Model", pystray.Menu(*(model_item(k) for k in MODELS))),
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
