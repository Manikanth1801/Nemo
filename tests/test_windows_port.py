"""App exclusion, the UI Automation safety floor and the tray's arguments on Windows."""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows backends")

if sys.platform == "win32":
    from freefall import cli, tray_win
    from freefall.act import windows as win_input
    from freefall.act.events import OSEvent
    from freefall.act.executor import Executor
    from freefall.capture import backends, exclude_win as ex
    from freefall.clock import SessionClock
    from freefall.commands import parse_line
    from freefall.decide.local import LocalDecider
    from freefall.safety.gate_win import WindowsSafetyGate
    from freefall.types import DisplayGeometry, Frame

    NAMES = ex.excluded_names()


def win(exe, rect, opaque=True):
    return ex.Window(exe, rect, rect, opaque)


def masked(windows, x, y):
    return ex.mask_for(windows, NAMES, 0, 0, 200, 200).getpixel((x, y)) == 255


def test_excluded_window_is_masked_and_others_are_not():
    wins = [win("chrome.exe", (10, 10, 50, 50)), win("calc.exe", (100, 100, 150, 150))]
    assert masked(wins, 20, 20)
    assert not masked(wins, 120, 120)


def test_opaque_window_on_top_reveals_only_itself():
    wins = [win("calc.exe", (20, 20, 60, 60)), win("chrome.exe", (0, 0, 200, 200))]
    assert not masked(wins, 40, 40)
    assert masked(wins, 100, 100)


def test_see_through_window_on_top_reveals_nothing():
    wins = [win("overlay.exe", (0, 0, 200, 200), opaque=False), win("outlook.exe", (0, 0, 200, 200))]
    assert masked(wins, 100, 100)


def test_excluded_window_on_top_masks_an_allowed_one():
    wins = [win("slack.exe", (20, 20, 60, 60)), win("calc.exe", (0, 0, 200, 200))]
    assert masked(wins, 40, 40)


def test_window_whose_process_cannot_be_read_is_masked():
    assert masked([win("", (0, 0, 50, 50))], 10, 10)


def test_display_origin_is_applied():
    mask = ex.mask_for([win("chrome.exe", (-100, 0, -50, 50))], NAMES, -200, 0, 200, 200)
    assert mask.getpixel((120, 10)) == 255 and mask.getpixel((20, 10)) == 0


def test_extra_names_add_to_the_defaults():
    names = ex.excluded_names(["MyBank", "vault.EXE"])
    assert {"mybank.exe", "vault.exe", "outlook.exe"} <= names


def backend_with(monkeypatch, snapshots):
    import mss
    from contextlib import nullcontext

    shot = SimpleNamespace(size=(200, 200), bgra=bytes([255]) * (200 * 200 * 4))
    monkeypatch.setattr(mss, "MSS", lambda: nullcontext(SimpleNamespace(grab=lambda _: shot)))
    it = iter(snapshots)

    def listing():
        value = next(it)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(ex, "list_windows", listing)
    return backends.make_backend("auto")


DISPLAY = DisplayGeometry(1, 0, 0, 200, 200, 1, True) if sys.platform == "win32" else None


def test_grab_masks_a_window_that_moved_during_it_in_both_places(monkeypatch):
    backend = backend_with(
        monkeypatch, [[win("teams.exe", (0, 0, 40, 40))], [win("teams.exe", (150, 150, 190, 190))]]
    )
    img = backend.grab(DISPLAY, 1280)
    assert img.getpixel((10, 10)) == (0, 0, 0)
    assert img.getpixel((170, 170)) == (0, 0, 0)
    assert img.getpixel((100, 100)) == (255, 255, 255)


def test_grab_returns_no_frame_when_windows_cannot_be_listed(monkeypatch):
    backend = backend_with(monkeypatch, [OSError("nope")])
    with pytest.raises(backends.CaptureError, match="nothing is captured"):
        backend.grab(DISPLAY, 1280)


def verdict_for(line, *, owner="calc.exe", names=()):
    async def probe(x, y):
        return list(names)

    gate = WindowsSafetyGate(LocalDecider(), excluded=NAMES, owner=lambda x, y: owner, names=probe, live=True)
    frame = Frame(jpeg=b"", width=200, height=200, t=0.0, display=DISPLAY)
    cmd = parse_line(line, width=200, height=200)
    return asyncio.run(gate.assess(cmd, frame, "Task: finish what I was doing"))


@pytest.mark.parametrize("label", ["Send", "Delete", "Pay now", "Submit"])
def test_pixel_click_on_a_risky_button_asks(label):
    assert verdict_for("click 100 100", names=[f'button "{label}"']).action == "confirm"


def test_pixel_click_on_an_ordinary_button_runs():
    assert verdict_for("click 100 100", names=['button "Next page"']).action == "allow"


def test_pixel_click_on_an_unnamed_target_asks():
    assert verdict_for("click 100 100").action == "confirm"


def test_drop_on_a_risky_target_asks():
    assert verdict_for("drag 10 10 100 100", names=['list item "Delete"']).action == "confirm"


@pytest.mark.parametrize("line", ["click 100 100", "double 100 100", "scroll 100 100 0 -3", "drag 10 10 100 100"])
def test_pointer_commands_into_an_excluded_app_are_denied(line):
    assert verdict_for(line, owner="outlook.exe", names=['button "Next"']).action == "deny"


@pytest.fixture
def sendinput(monkeypatch):
    backend = win_input.WindowsBackend()
    sent = []
    monkeypatch.setattr(backend, "_dispatch", sent.append)
    return backend, sent


@pytest.mark.parametrize("event", [OSEvent("key_down", key="a"), OSEvent("unicode", text="hi")] if sys.platform == "win32" else [])
def test_keys_are_not_sent_while_an_excluded_app_has_focus(sendinput, monkeypatch, event):
    backend, sent = sendinput
    monkeypatch.setattr(ex, "foreground_exe", lambda: "slack.exe")
    with pytest.raises(win_input.ExcludedTarget):
        backend.post(event)
    assert sent == []


def test_mouse_down_is_not_sent_over_an_excluded_app(sendinput, monkeypatch):
    backend, sent = sendinput
    monkeypatch.setattr(ex, "exe_at_point", lambda x, y: "chrome.exe")
    with pytest.raises(win_input.ExcludedTarget):
        backend.post(OSEvent("mouse_down", 50, 50, button="left"))
    assert sent == []


def test_releases_go_through_over_an_excluded_app(sendinput, monkeypatch):
    backend, sent = sendinput
    monkeypatch.setattr(ex, "foreground_exe", lambda: "slack.exe")
    monkeypatch.setattr(ex, "exe_at_point", lambda x, y: "slack.exe")
    backend.post(OSEvent("key_up", key="shift"))
    backend.post(OSEvent("mouse_up", 50, 50, button="left"))
    assert len(sent) == 2


def test_executor_reports_a_refused_event_as_an_error(monkeypatch):
    class Refusing:
        def post(self, event):
            raise win_input.ExcludedTarget("refused: excluded")

    executor = Executor(Refusing(), SessionClock(), live=True)
    res = asyncio.run(executor.execute(parse_line('type "hello"'), None))
    assert res.error == "refused: excluded" and not res.injected and res.events == []


@pytest.mark.parametrize(
    "demo,live,expected", [(True, False, "--dry-run"), (True, True, "--dry-run"), (False, False, "--dry-run"), (False, True, "--live")]
)
def test_tray_mode(demo, live, expected):
    args = tray_win.run_args(demo=demo, live=live, text="hi")
    assert args[:2] == ["run", expected]
    assert "--yes-live" not in args and "--no-confirm" not in args


@pytest.mark.parametrize("text", ["--yes-live", "--live", "--no-confirm", "open notepad"])
def test_tray_text_cannot_become_a_flag(text):
    args = cli.build_parser().parse_args(tray_win.run_args(demo=False, live=False, text=text))
    assert args.text == text and not args.live and not args.yes_live


def test_tray_live_lasts_one_request(monkeypatch):
    spawned = []
    monkeypatch.setattr(tray_win, "spawn", spawned.append)
    app = tray_win.App()
    app.demo, app.live_next = False, True
    app.launch(text="one")
    app.launch(text="two")
    assert [a[1] for a in spawned] == ["--live", "--dry-run"]
