"""freefall.live_win end to end: the in-process brain, a scripted live model,
the real WebSocket protocol, the real gate and Executor, and a recording
stub where SendInput would be. Nothing is captured, recorded or injected."""

from __future__ import annotations

import asyncio
import struct
import sys
from io import BytesIO

import pytest
from PIL import Image

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="live_win is the Windows client")

from brain_host import as_brain_host  # noqa: E402

from freefall import live_win  # noqa: E402
from freefall.act.interrupt import ESC_KEYCODE, UserInputMonitor  # noqa: E402
from freefall.config import Config  # noqa: E402
from freefall.live import fake  # noqa: E402
from freefall.live.base import LiveEvent  # noqa: E402
from freefall.live.resolve import Found, Resolver  # noqa: E402
from freefall.safety import gate_win  # noqa: E402
from freefall.safety.killswitch import KillSwitch  # noqa: E402
from freefall.server import dispatch  # noqa: E402
from freefall.types import DisplayGeometry, Frame  # noqa: E402

# A 1920x1080 primary display seen as a 640x360 frame: frame pixels x3.
DISPLAY = DisplayGeometry(1, 0.0, 0.0, 1920.0, 1080.0, 1.0)
VOICE = struct.pack("<h", 12000) * 2400  # 100 ms, loud
QUIET = b"\x00\x00" * 2400
CLICK_AND_TYPE = [[("act", {"lines": ['click @"Next button"', 'type "hello"']})]]


def jpeg() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (640, 360), (200, 200, 200)).save(buf, "JPEG")
    return buf.getvalue()


class Recorder:
    """Stands in for SendInput: records what would have been injected."""

    name = "recorder"

    def __init__(self):
        self.posted = []
        self.on_post = None

    def post(self, e):
        self.posted.append(e)
        if self.on_post:
            self.on_post(e)


class Speaker:
    def __init__(self):
        self.fed = 0
        self.flushes = 0

    def feed(self, pcm):
        self.fed += len(pcm)

    def flush(self):
        self.flushes += 1


async def until(predicate, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


class Run:
    """One brain plus one live_win client, talking over loopback."""

    def __init__(self, monkeypatch, *, drive, script=CLICK_AND_TYPE, answer=False, backend_cls=fake.FakeLiveBackend):
        as_brain_host(monkeypatch, "windows")
        # A scripted model is held to dry-run; this one stands in for Gemini Live.
        monkeypatch.setattr(dispatch, "SCRIPTED_VENDORS", set())
        self.backends = []

        def create(model, config, silence_ms=300, **kw):
            b = backend_cls(model, script=script, silence_ms=100)
            self.backends.append(b)
            return b

        monkeypatch.setattr(fake, "create", create)

        async def find(resolver, target, *, wait_s=1.5):
            return Found(x=320, y=180, label=target, via="ax", ms=0.0)

        monkeypatch.setattr(Resolver, "find", find)
        self.cfg = Config(provider="fake", decider="local", grounder="", live_provider="fake:script")
        self.drive = drive
        self.answer = answer
        self.asked = []
        self.lines = []
        self.recorder = Recorder()
        self.speaker = Speaker()
        self.killswitch = KillSwitch()

    async def confirm(self, summary, timeout_s):
        self.asked.append(summary)
        return self.answer

    async def __aenter__(self):
        from websockets.asyncio.client import connect

        self._brain = live_win.brain(self.cfg)
        url = await self._brain.__aenter__()
        self._ws = connect(url, proxy=None)
        ws = await self._ws.__aenter__()
        self.monitor = UserInputMonitor(
            self.killswitch,
            on_user_input=lambda *a: self.client.user_input(*a),
            on_kill=lambda: self.client.escape(),
        )
        self.client = live_win.LiveWinClient(
            ws,
            display=DISPLAY,
            drive=self.drive,
            confirm=self.confirm,
            monitor=self.monitor,
            killswitch=self.killswitch,
            injector=self.recorder if self.drive else None,
            player=self.speaker,
            out=self.lines.append,
        )
        await self.client.start()
        self.receiving = asyncio.create_task(self.client.receive())
        await self.client.send_frame(Frame(jpeg(), 640, 360, 0.0, display=DISPLAY))
        await until(lambda: self.client.live_on)
        return self

    async def __aexit__(self, *exc):
        self.receiving.cancel()
        await asyncio.gather(self.receiving, return_exceptions=True)
        await self._ws.__aexit__(*exc)
        await self._brain.__aexit__(*exc)

    async def speak(self):
        await self.client.send_audio(VOICE)
        for _ in range(3):
            await self.client.send_audio(QUIET)

    async def act_result(self):
        backend = self.backends[0]
        await until(lambda: any(name == "act" for name, _ in backend.results))
        return next(result for name, result in backend.results if name == "act")


def kinds(events):
    return [e.kind for e in events]


def test_dry_run_prints_and_injects_nothing(monkeypatch):
    async def go():
        async with Run(monkeypatch, drive=False) as r:
            await r.speak()
            result = await r.act_result()
            assert result["ok"], result
            assert r.recorder.posted == []
            assert "[dry-run] click 320 180" in r.lines and '[dry-run] type "hello"' in r.lines
            assert r.asked == []

    asyncio.run(go())


def test_drive_clicks_at_the_mapped_point_and_types(monkeypatch):
    async def go():
        async with Run(monkeypatch, drive=True) as r:
            await r.speak()
            result = await r.act_result()
            assert result["ok"], result
            down = next(e for e in r.recorder.posted if e.kind == "mouse_down")
            assert (down.x, down.y) == (961.5, 541.5)
            assert any(e.kind == "unicode" and e.text == "hello" for e in r.recorder.posted)
            assert r.asked == []

    asyncio.run(go())


@pytest.mark.parametrize("answer", [False, True])
def test_a_click_on_send_asks_and_only_a_yes_runs_it(monkeypatch, answer):
    monkeypatch.setattr(gate_win, "_names_at", lambda x, y: ['button "Send"'])

    async def go():
        async with Run(monkeypatch, drive=True, answer=answer) as r:
            await r.speak()
            result = await r.act_result()
            assert r.asked == ["click 320 180"]
            assert result["ok"] is answer
            assert ("mouse_down" in kinds(r.recorder.posted)) is answer

    asyncio.run(go())


def test_a_click_into_an_excluded_app_is_denied_before_the_client(monkeypatch):
    from freefall.capture import exclude_win

    monkeypatch.setattr(exclude_win, "exe_at_point", lambda x, y: "outlook.exe")

    async def go():
        async with Run(monkeypatch, drive=True, answer=True) as r:
            await r.speak()
            result = await r.act_result()
            assert not result["ok"] and r.asked == []
            assert r.recorder.posted == []

    asyncio.run(go())


def test_your_input_while_a_command_runs_takes_over(monkeypatch):
    async def go():
        async with Run(monkeypatch, drive=True) as r:
            r.recorder.on_post = lambda e: r.monitor.handle("mouse_move", None, False) if e.kind == "mouse_move" else None
            await r.speak()
            result = await r.act_result()
            assert not result["ok"]
            assert "mouse_down" not in kinds(r.recorder.posted)
            assert "unicode" not in kinds(r.recorder.posted)
            assert not r.killswitch.stopped  # takeover stops the command, not the session

    asyncio.run(go())


def test_drive_is_refused_when_the_input_monitor_failed(monkeypatch):
    async def go():
        async with Run(monkeypatch, drive=True) as r:
            r.monitor.error = "could not install keyboard hook"
            await r.speak()
            result = await r.act_result()
            assert not result["ok"]
            assert r.recorder.posted == []

    asyncio.run(go())


def test_esc_twice_ends_live_and_the_session(monkeypatch):
    async def go():
        async with Run(monkeypatch, drive=True) as r:
            r.monitor.handle("key_down", ESC_KEYCODE, False, now=10.0)
            r.monitor.handle("key_down", ESC_KEYCODE, False, now=10.3)
            await until(r.client.done.is_set)
            assert r.killswitch.stopped
            await until(lambda: "live: off" in r.lines)

    asyncio.run(go())


class Talker(fake.FakeLiveBackend):
    """Says something, then is cut off by the user."""

    async def _respond(self, calls):
        await self.q.put(LiveEvent("audio_out", audio=b"\x10\x00" * 2400))
        await self.q.put(LiveEvent("interrupted"))
        await self.q.put(LiveEvent("turn_complete"))


def test_agent_voice_plays_and_an_interruption_flushes_it(monkeypatch):
    async def go():
        async with Run(monkeypatch, drive=False, backend_cls=Talker) as r:
            await r.speak()
            await until(lambda: r.speaker.fed == 4800 and r.speaker.flushes >= 2)

    asyncio.run(go())


def test_live_without_typing_live_starts_nothing(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt="": "yes")
    started = []
    monkeypatch.setattr(live_win, "run", lambda drive: started.append(drive))
    assert live_win.main(["--live"]) == 2 and started == []


def test_the_live_client_rejects_drive_without_an_input_backend():
    with pytest.raises(ValueError):
        live_win.LiveWinClient(
            None, display=DISPLAY, drive=True, confirm=None, monitor=None, killswitch=KillSwitch()
        )
