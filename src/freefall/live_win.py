"""Live mode on Windows in one Python process: talk, it sees the screen and acts.

    python -m freefall.live_win [--live]

The brain runs on a loopback port in this process, and this module connects to
it as a client over the brain's own protocol (session.create, live.start):
microphone audio (PCM16, 24 kHz) and masked screen frames go in, the live
model's voice comes back and plays, and computer.commands run here through
parse_line and the Executor.

Dry-run is the default: every command is printed and nothing is injected.
Drive needs --live and typing "live" at the prompt; nothing else turns it on.
In drive, Esc twice stops everything, any input of yours while a command runs
takes over (the rest is dropped and held keys are let go), and drive is
refused while the input monitor is not running. A confirmation is a topmost
dialog that defaults to Deny; after a yes, focus goes back to the window that
had it, or the answer counts as no.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import threading
import time
from collections import OrderedDict
from contextlib import asynccontextmanager, suppress
from typing import Awaitable, Callable

from .act.executor import Executor
from .act.quartz import DryRunBackend
from .clock import SessionClock
from .commands import Command, parse_line
from .safety.killswitch import KillSwitch
from .server.session import HEADER
from .types import DisplayGeometry, Frame

RATE = 24_000
CHUNK_MS = 40
FRAMES_KEPT = 64
CONSENT_WORD = "live"
CONFIRM_MAX_S = 60.0

Confirm = Callable[[str, float], Awaitable[bool]]


@asynccontextmanager
async def brain(cfg):
    """The brain's WebSocket endpoint on an ephemeral loopback port; yields its URL."""
    from websockets.asyncio.server import serve

    from .server import Hub, ws_logger

    hub = Hub(cfg)
    async with serve(hub.websocket, "127.0.0.1", 0, max_size=8 << 20, origins=[None], logger=ws_logger()) as server:
        yield f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1/session"


def display_info(d: DisplayGeometry) -> dict:
    """session.create's Display: physical pixels on Windows, so scale 1."""
    return dict(id=d.display_id, width_pt=d.width_pt, height_pt=d.height_pt, scale=1, origin=[d.x, d.y])


class Player:
    """The agent's voice: PCM16 24 kHz mono played as it arrives. flush()
    drops what has not played yet (the user interrupted)."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._stream = None

    def start(self) -> None:
        import sounddevice as sd

        self._stream = sd.RawOutputStream(samplerate=RATE, channels=1, dtype="int16", callback=self._fill)
        self._stream.start()

    def _fill(self, out, frames, t, status) -> None:
        n = len(out)
        with self._lock:
            chunk = bytes(self._buf[:n])
            del self._buf[:n]
        out[:] = chunk.ljust(n, b"\x00")

    def feed(self, pcm: bytes) -> None:
        with self._lock:
            self._buf.extend(pcm)

    def flush(self) -> None:
        with self._lock:
            self._buf.clear()

    def close(self) -> None:
        if self._stream is not None:
            with suppress(Exception):
                self._stream.stop()
                self._stream.close()
            self._stream = None


class LiveWinClient:
    """One client session: sends frames and audio, runs computer.commands,
    answers confirm.request, and turns Esc twice and takeover into nacks.

    `injector` is the input backend for drive (SendInput in `run`, a
    recording stub in tests); without `drive` it is never used. `monitor`
    is the UserInputMonitor whose callbacks are `user_input` and `escape`."""

    def __init__(
        self,
        ws,
        *,
        display: DisplayGeometry,
        drive: bool,
        confirm: Confirm,
        monitor,
        killswitch: KillSwitch,
        injector=None,
        player: Player | None = None,
        clock: SessionClock | None = None,
        out: Callable[[str], None] = print,
    ):
        if drive and injector is None:
            raise ValueError("drive needs an input backend")
        self.ws = ws
        self.display = display
        self.drive = drive
        self.confirm = confirm
        self.monitor = monitor
        self.killswitch = killswitch
        self.player = player
        self.clock = clock or SessionClock()
        self.out = out
        self.loop: asyncio.AbstractEventLoop | None = None
        self.frames: OrderedDict[int, Frame] = OrderedDict()
        self.frame_seq = 0
        self.audio_seq = 0
        self.dry = Executor(DryRunBackend(), self.clock)
        self.live = Executor(injector, self.clock, KillSwitch(), live=True) if drive else None
        if self.live is not None:
            self.live.user_event_count = lambda: monitor.user_events
        self.running_since: float | None = None  # time.monotonic when the running drive command started
        self.live_on = False
        self.failed = False  # live ended with an error
        self.done = asyncio.Event()
        self.tasks: set[asyncio.Task] = set()

    async def send(self, kind: str, **data) -> None:
        await self.ws.send(json.dumps({"type": kind, "data": data}))

    async def start(self, provider: str | None = None) -> None:
        self.loop = asyncio.get_running_loop()
        mode = "drive" if self.drive else "dry-run"
        await self.send(
            "session.create",
            client="freefall-live-win",
            platform="windows",
            displays=[display_info(self.display)],
            modes=["dry-run", "drive"] if self.drive else ["dry-run"],
            mode=mode,
            drive_consent=self.drive,
            capabilities=["live", "voice.out"],
        )
        await self.send("live.start", provider=provider, speak=True)

    async def send_frame(self, frame: Frame) -> None:
        """A frame from the masked capture path; kept by seq so a command maps
        through the frame it was planned on."""
        self.frame_seq += 1
        self.frames[self.frame_seq] = frame
        while len(self.frames) > FRAMES_KEPT:
            self.frames.popitem(last=False)
        await self.ws.send(HEADER.pack(1, self.clock.now(), self.frame_seq) + frame.jpeg)
        await self.send("media.frame.meta", seq=self.frame_seq, display=self.display.display_id)

    async def send_audio(self, pcm: bytes) -> None:
        self.audio_seq += 1
        await self.ws.send(HEADER.pack(2, self.clock.now(), self.audio_seq) + pcm)

    # ---------------------------------------------------- hook thread callbacks
    def user_input(self, kind: str, keycode: int | None, at: float) -> None:
        """Your own input. While a drive command runs it takes over: the
        command stops between events and the brain is told."""
        since = self.running_since
        if self.live is None or since is None or at < since:
            return
        self.live.killswitch.trigger("you took over")

    def escape(self) -> None:
        """Esc twice: stop the running command now, then end the session."""
        if self.live is not None:
            self.live.killswitch.trigger("Esc pressed twice")
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self._spawn, self._escape())

    def _spawn(self, coro) -> None:
        task = asyncio.ensure_future(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _escape(self) -> None:
        self.out("Esc twice: stopping.")
        with suppress(Exception):
            await self.send("computer.input.nack", scope="escape", cmd_ids=[])
        self.done.set()

    # ------------------------------------------------------------- commands
    async def run_command(self, item: dict) -> dict:
        cmd_id = item.get("cmd_id")

        def result(error: str | None = None) -> dict:
            r = dict(cmd_id=cmd_id, ok=error is None, at=self.clock.now())
            if error is not None:
                r["error"] = error
            return r

        line = item.get("line")
        frame = self.frames.get(item.get("frame_seq"))
        if frame is None or not isinstance(line, str):
            return result("stale_target: no such frame")
        cmd = parse_line(line, width=frame.width, height=frame.height)
        if not isinstance(cmd, Command):
            return result("bad_command")
        if item.get("mode") != "drive":
            res = await self.dry.execute(cmd, frame)
            self.dry.backend.posted.clear()
            self.out(f"[dry-run] {cmd.raw}")
            return result(res.error)
        if self.live is None:
            return result("drive refused: started in dry-run")
        if self.killswitch.stopped or self.monitor.error:
            return result("drive refused: the input monitor is not running")
        self.live.killswitch = KillSwitch()
        self.running_since = time.monotonic()
        try:
            res = await self.live.execute(cmd, frame)
        finally:
            self.running_since = None
        self.out(f"[drive] {cmd.raw}" + (f" ({res.error})" if res.error else ""))
        if self.live.killswitch.stopped and not self.killswitch.stopped:
            await self.send("computer.input.nack", scope="user-input", cmd_ids=[cmd_id])
            return result("interrupted: you took over")
        await self.report_held()
        return result(res.error)

    async def report_held(self) -> None:
        held = list(self.live.held.keys) + (["mouse_" + self.live.held.button] if self.live.held.button else [])
        x, y = self.live.pointer or (0.0, 0.0)
        await self.send("client.state", held=held, pointer=dict(x=x, y=y))

    async def answer(self, d: dict) -> None:
        approved = False
        try:
            countdown = min(float(d.get("countdown_s") or CONFIRM_MAX_S), CONFIRM_MAX_S)
            async with asyncio.timeout(countdown):
                approved = await self.confirm(str(d.get("summary", "")), countdown) is True
        except Exception:
            approved = False
        self.out(f"[confirm] {d.get('summary', '')}: {'allowed' if approved else 'denied'}")
        await self.send("confirm.reply", confirm_id=d["confirm_id"], approved=approved)

    # --------------------------------------------------------------- receive
    async def receive(self) -> None:
        try:
            async for msg in self.ws:
                if isinstance(msg, bytes):
                    kind, _, _ = HEADER.unpack_from(msg)
                    if kind == 3 and self.player is not None:
                        self.player.feed(msg[HEADER.size :])
                    continue
                event = json.loads(msg)
                await self.on_event(event["type"], event["data"])
        finally:
            self.done.set()

    async def on_event(self, kind: str, d: dict) -> None:
        match kind:
            case "computer.commands":
                results = [await self.run_command(item) for item in d.get("cmds", [])]
                await self.send("computer.command.results", results=results)
            case "confirm.request":
                self._spawn(self.answer(d))
            case "live.activity":
                if self.player is not None and (d.get("interrupted") or (d.get("who") == "user" and d.get("active"))):
                    self.player.flush()
            case "live.transcript":
                if d.get("final"):
                    self.out(f"{'you' if d.get('role') == 'user' else 'agent'}: {d.get('text', '')}")
            case "say":
                self.out(f"agent: {d.get('text', '')}")
            case "live.state":
                if d.get("on"):
                    self.live_on = True
                    self.out(f"live: on ({d.get('provider')})")
                else:
                    self.out("live: off" + (f" ({d['error']})" if d.get("error") else ""))
                    self.failed = self.failed or bool(d.get("error"))
                    self.done.set()
            case "computer.label.updated":
                if d.get("label") in ("Listening", "Paused") and self.live is not None:
                    self.live.release_all()
            case "error":
                self.out(f"error ({d.get('code')}): {d.get('message')}")


# ------------------------------------------------------------------ Windows only
def _foreground():
    import ctypes

    return ctypes.WinDLL("user32").GetForegroundWindow()


def _give_focus_back(hwnd) -> bool:
    """Bring back the window that had focus before the dialog, so approved
    keys go where they were planned. False when Windows would not."""
    import ctypes

    user32 = ctypes.WinDLL("user32")
    if not hwnd:
        return False
    user32.SetForegroundWindow(hwnd)
    return user32.GetForegroundWindow() == hwnd


def _dialog(summary: str, timeout_s: float) -> bool:
    import tkinter as tk

    before = _foreground()
    answer = [False]
    root = tk.Tk()
    root.title("Freefall: allow this?")
    root.attributes("-topmost", True)
    root.resizable(False, False)
    tk.Label(root, text=summary[:400], wraplength=440, justify="left").pack(padx=16, pady=(16, 8))
    row = tk.Frame(root)
    row.pack(pady=(0, 16))

    def close(ok: bool) -> None:
        answer[0] = ok
        root.destroy()

    deny = tk.Button(row, text="Deny", width=10, default="active", command=lambda: close(False))
    allow = tk.Button(row, text="Allow", width=10, command=lambda: close(True))
    deny.pack(side="left", padx=6)
    allow.pack(side="left", padx=6)
    root.bind("<Return>", lambda _: close(False))
    root.bind("<Escape>", lambda _: close(False))
    root.protocol("WM_DELETE_WINDOW", lambda: close(False))
    root.after(int(timeout_s * 1000), lambda: close(False))
    root.after(0, lambda: (root.lift(), root.focus_force(), deny.focus_set()))
    root.mainloop()
    return answer[0] and _give_focus_back(before)


async def dialog_confirm(summary: str, timeout_s: float) -> bool:
    return await asyncio.to_thread(_dialog, summary, timeout_s)


async def run(drive: bool) -> int:
    from websockets.asyncio.client import connect

    from .act.interrupt import UserInputMonitor
    from .act.windows import WindowsBackend
    from .capture.backends import MaskedMSSBackend
    from .capture.capturer import Capturer
    from .capture.displays_win import list_displays
    from .capture.exclude_win import excluded_names
    from .capture.gate import ChangeGate
    from .capture.ring import FrameRing
    from .config import load_config

    cfg = load_config()
    display = list_displays()[0]  # the primary display
    killswitch = KillSwitch()
    holder: dict = {}
    monitor = UserInputMonitor(
        killswitch,
        on_user_input=lambda *a: holder["client"].user_input(*a) if "client" in holder else None,
        on_kill=lambda: holder["client"].escape() if "client" in holder else None,
    )
    monitor.start()
    if drive and monitor.error:
        print(f"Drive refused: {monitor.error}. Nothing started.")
        monitor.stop()
        return 2
    if monitor.error:
        print(f"Esc twice will not work: {monitor.error}. Ctrl+C quits.")
    injector = None
    if drive:
        injector = WindowsBackend()
        injector.excluded = excluded_names(cfg.exclude_bundle_ids)
    player = Player()
    loop = asyncio.get_running_loop()
    frames: asyncio.Queue[Frame] = asyncio.Queue(maxsize=8)
    audio: asyncio.Queue[bytes] = asyncio.Queue(maxsize=100)

    def offer(q: asyncio.Queue, item) -> None:
        with suppress(asyncio.QueueFull):
            q.put_nowait(item)

    clock = SessionClock()
    capturer = Capturer(
        MaskedMSSBackend(cfg.exclude_bundle_ids),
        display,
        clock,
        FrameRing(4),
        fps=cfg.fps,
        max_edge=cfg.max_edge,
        jpeg_quality=cfg.jpeg_quality,
        gate=ChangeGate(cfg.change_threshold, cfg.heartbeat_s),
        on_frame=lambda f: loop.call_soon_threadsafe(offer, frames, f),
        on_capture_lost=lambda: killswitch.trigger("screen capture failed"),
    )
    import sounddevice as sd

    mic = sd.RawInputStream(
        samplerate=RATE,
        channels=1,
        dtype="int16",
        blocksize=RATE * CHUNK_MS // 1000,
        callback=lambda data, n, t, status: loop.call_soon_threadsafe(offer, audio, bytes(data)),
    )
    print(f"freefall live_win | {'DRIVE: it moves your mouse and types' if drive else 'dry-run: nothing is injected'}")
    print("Esc twice stops. Ctrl+C quits.")
    async with brain(cfg) as url, connect(url, proxy=None, max_size=8 << 20) as ws:
        client = LiveWinClient(
            ws,
            display=display,
            drive=drive,
            confirm=dialog_confirm,
            monitor=monitor,
            killswitch=killswitch,
            injector=injector,
            player=player,
            clock=clock,
        )
        holder["client"] = client
        await client.start()

        async def pump(q: asyncio.Queue, send) -> None:
            while True:
                await send(await q.get())

        player.start()
        capturer.start()
        mic.start()
        workers = [
            asyncio.create_task(client.receive()),
            asyncio.create_task(pump(frames, client.send_frame)),
            asyncio.create_task(pump(audio, client.send_audio)),
        ]
        try:
            while not client.done.is_set():
                if killswitch.stopped and not client.tasks:
                    print(f"Stopped: {killswitch.reason}")
                    break
                with suppress(TimeoutError):
                    async with asyncio.timeout(0.25):
                        await client.done.wait()
        finally:
            mic.stop()
            mic.close()
            capturer.stop()
            player.close()
            if client.live is not None:
                client.live.release_all()
            for w in workers:
                w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            monitor.stop()
    return 1 if client.failed else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m freefall.live_win", description=__doc__.split("\n\n")[0])
    p.add_argument("--live", action="store_true", help='drive: inject real input (asks you to type "live")')
    args = p.parse_args(argv)
    if sys.platform != "win32":
        print("freefall.live_win runs on Windows only.")
        return 2
    drive = False
    if args.live:
        try:
            typed = input(f'Drive mode moves your mouse and types for you. Type "{CONSENT_WORD}" to allow it: ')
        except EOFError:
            typed = ""
        if typed.strip() != CONSENT_WORD:
            print("Not confirmed. Nothing started.")
            return 2
        drive = True
    try:
        return asyncio.run(run(drive))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
