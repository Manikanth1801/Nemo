"""Focus after a terminal confirmation, confirmation time, and elevated targets.

No real input is injected and no real focus changes: SendInput and the window
API are replaced.
"""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import pytest

from freefall import commands as C
from freefall.act.executor import Executor
from freefall.clock import SessionClock
from freefall.decide.fake import FakeDecider
from freefall.safety import KillSwitch
from freefall.safety.gate import Verdict

from test_brain import make

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only")

TERMINAL, NOTEPAD, OUTLOOK = 10, 20, 30
EXES = {TERMINAL: "windowsterminal.exe", NOTEPAD: "notepad.exe", OUTLOOK: "outlook.exe"}


class Desktop:
    def __init__(self, *zorder: int, can_activate: bool = True) -> None:
        self.zorder = list(zorder)
        self.pids = {h: h + 1000 for h in EXES}
        self.can_activate = can_activate

    def foreground(self):
        return self.zorder[0]

    def exe(self, hwnd):
        return EXES[hwnd] if hwnd in self.zorder else ""

    def pid(self, hwnd):
        return self.pids[hwnd] if hwnd in self.zorder else 0

    def usable(self, hwnd):
        return hwnd in self.zorder

    def below(self, hwnd):
        return self.zorder[self.zorder.index(hwnd) + 1 :]

    def activate(self, hwnd):
        if self.can_activate:
            self.focus(hwnd)

    def focus(self, hwnd):
        self.zorder.remove(hwnd)
        self.zorder.insert(0, hwnd)


@pytest.fixture
def live(monkeypatch):
    from freefall.act.windows import WindowsBackend
    from freefall.act import focus_win
    from freefall.capture import exclude_win
    from freefall.decide.local import LocalDecider
    from freefall.safety.gate_win import WindowsSafetyGate

    monkeypatch.setattr(focus_win, "RESTORE_POLL_S", 0)
    excluded = exclude_win.excluded_names()
    desk = Desktop(NOTEPAD, TERMINAL)
    monkeypatch.setattr(exclude_win, "foreground_exe", lambda: desk.exe(desk.foreground()))
    backend = WindowsBackend.__new__(WindowsBackend)
    backend.excluded = excluded
    backend._target_elevated = lambda point: False
    backend._vk_inputs = lambda vk, up: [vk]
    received: list[str] = []
    backend._dispatch = lambda inputs: received.append(desk.exe(desk.foreground()))
    messages: list[str] = []
    focus = focus_win.FocusReturn(excluded, messages.append, api=desk)

    def run(during_prompt=lambda: None, answer=True):
        async def console(cmd, verdict):
            desk.focus(TERMINAL)
            during_prompt()
            return answer

        gate = WindowsSafetyGate(LocalDecider(), excluded=excluded, live=True, confirm=focus.wrap(console))
        cmd = C.parse_line("press return")

        async def go():
            verdict = await gate.finalize(cmd, Verdict("confirm", "sends"))
            if verdict.action == "deny":
                return "denied"
            return (await Executor(backend, SessionClock(), KillSwitch(), live=True).execute(cmd, None)).error

        return asyncio.run(go())

    return SimpleNamespace(desk=desk, run=run, received=received, messages=messages, focus=focus)


def test_approved_keys_go_to_the_app_that_had_focus(live):
    assert live.run() is None
    assert live.received and set(live.received) == {"notepad.exe"}


def test_console_already_focused_picks_the_window_behind_it(live):
    live.desk.focus(TERMINAL)
    assert live.run() is None
    assert set(live.received) == {"notepad.exe"}


def test_excluded_window_behind_the_console_is_not_skipped_over(live):
    live.desk.zorder[:] = [TERMINAL, OUTLOOK, NOTEPAD]
    assert live.run() == "denied"
    assert not live.received


def test_excluded_app_in_front_is_not_swapped_for_another(live):
    live.desk.zorder[:] = [OUTLOOK, NOTEPAD, TERMINAL]
    assert live.run() == "denied"
    assert not live.received


def test_focus_that_cannot_be_restored_denies(live):
    live.desk.can_activate = False
    assert live.run() == "denied"
    assert not live.received
    assert "would not give focus back to notepad.exe" in live.messages[-1]


def test_window_closed_during_the_prompt_denies(live):
    assert live.run(lambda: live.desk.zorder.remove(NOTEPAD)) == "denied"
    assert not live.received


def test_window_handle_reused_by_another_process_denies(live):
    assert live.run(lambda: live.desk.pids.update({NOTEPAD: 9999})) == "denied"
    assert not live.received


def test_declined_confirmation_leaves_focus_alone(live):
    assert live.run(answer=False) == "denied"
    assert live.desk.foreground() == TERMINAL


def test_run_start_gives_focus_to_the_window_behind_the_console(live):
    live.desk.focus(TERMINAL)
    assert asyncio.run(live.focus.before_run())
    assert live.desk.foreground() == NOTEPAD


def test_run_start_fails_closed_when_focus_cannot_move(live):
    live.desk.focus(TERMINAL)
    live.desk.can_activate = False
    assert not asyncio.run(live.focus.before_run())


@pytest.mark.parametrize("slow", ["confirmation", "input"])
def test_max_seconds_excludes_time_waiting_for_a_confirmation(slow):
    brain, provider, backend, _ = make(
        'type "sample"\n',
        decider=FakeDecider({"risk": 4, "step_done": 0.0}),
        dry_run=False,
        max_turns=2,
        max_seconds=60,
        app_response_timeout_s=0.01,
    )
    brain.executor.live = True
    brain.gate.live = True
    skew = [0.0]
    real_now = brain.clock.now
    brain.clock.now = lambda: real_now() + skew[0]

    async def confirm(cmd, verdict):
        if slow == "confirmation":
            skew[0] += 500
        return True

    brain.gate.confirm = confirm
    post = backend.post

    def posted(event):
        post(event)
        if slow == "input":
            skew[0] += 500

    backend.post = posted
    result = asyncio.run(brain.run("next field"))
    assert skew[0] >= 500
    if slow == "confirmation":
        assert result.status != "timeout" and len(provider.calls) == 2
    else:
        assert result.status == "timeout" and len(provider.calls) == 1


def backend_for(monkeypatch, *, target_elevated: bool, self_elevated: bool):
    from freefall.act import focus_win
    from freefall.act.windows import WindowsBackend
    from freefall.capture import exclude_win

    monkeypatch.setattr(exclude_win, "foreground_exe", lambda: "regedit.exe")
    monkeypatch.setattr(exclude_win, "exe_at_point", lambda x, y: "regedit.exe")
    monkeypatch.setattr(focus_win, "is_elevated", lambda pid: self_elevated)
    b = WindowsBackend.__new__(WindowsBackend)
    b.excluded = exclude_win.excluded_names()
    b._target_elevated = lambda point: target_elevated
    b._vk_inputs = lambda vk, up: [vk]
    b._move_inputs = lambda x, y: []
    sent: list = []
    b._dispatch = sent.append
    return b, sent


@pytest.mark.parametrize(
    "event",
    [
        {"kind": "key_down", "key": "a"},
        {"kind": "unicode", "text": "hi"},
        {"kind": "mouse_down", "x": 5, "y": 5},
        {"kind": "scroll", "x": 5, "y": 5, "dy": -1},
    ],
    ids=lambda e: e["kind"],
)
def test_input_into_an_elevated_window_is_refused(monkeypatch, event):
    from freefall.act.events import OSEvent
    from freefall.act.windows import ExcludedTarget

    b, sent = backend_for(monkeypatch, target_elevated=True, self_elevated=False)
    with pytest.raises(ExcludedTarget, match="regedit.exe is running as administrator"):
        b.post(OSEvent(**event))
    assert not sent


@pytest.mark.parametrize("target,own", [(False, False), (True, True)], ids=["normal-target", "both-elevated"])
def test_input_is_sent_when_uipi_does_not_apply(monkeypatch, target, own):
    from freefall.act.events import OSEvent

    b, sent = backend_for(monkeypatch, target_elevated=target, self_elevated=own)
    b.post(OSEvent("key_down", key="a"))
    assert sent


def test_releases_always_go_through(monkeypatch):
    from freefall.act.events import OSEvent

    b, sent = backend_for(monkeypatch, target_elevated=True, self_elevated=False)
    b.post(OSEvent("key_up", key="a"))
    assert sent
