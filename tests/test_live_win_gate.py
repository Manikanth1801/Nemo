"""The server's gate on a Windows brain checks what a wire frame's pointer
lines land on, as the CLI's gate does, and asks when it cannot place them."""

from __future__ import annotations

import asyncio
import sys
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the Windows gate reads this desktop")

from brain_host import as_brain_host  # noqa: E402

from freefall.capture import exclude_win  # noqa: E402
from freefall.commands import parse_line  # noqa: E402
from freefall.config import Config  # noqa: E402
from freefall.server.dispatch import WireGate  # noqa: E402
from freefall.server.session import Session  # noqa: E402
from freefall.types import Frame  # noqa: E402

PRIMARY = dict(id=1, width_pt=1920, height_pt=1080, scale=1, origin=[0, 0])


def verdict(monkeypatch, line, *, displays=(), meta=None, owner="calc.exe"):
    as_brain_host(monkeypatch, "windows")
    seen = []

    def owner_at(x, y):
        seen.append((x, y))
        return owner

    monkeypatch.setattr(exclude_win, "exe_at_point", owner_at)
    s = Session(Config(provider="fake", decider="local"), ws=AsyncMock())
    s.platform = "windows"
    s.displays = {d["id"]: d for d in displays}
    frame = Frame(b"", 640, 360, 0.0, meta=meta or {"display": 1})
    cmd = parse_line(line, width=640, height=360)
    return asyncio.run(WireGate(s, None).assess(cmd, frame, "Task: next page")), seen


def test_a_click_on_a_placed_frame_is_named_and_runs(monkeypatch):
    v, seen = verdict(monkeypatch, "click 320 180", displays=[PRIMARY])
    assert v.action == "allow" and seen == [(961.5, 541.5)]


@pytest.mark.parametrize("line", ["click 320 180", "double 320 180", "drag 10 10 20 20", "scroll 320 180 0 -3"])
def test_a_pointer_line_on_a_frame_with_no_geometry_asks(monkeypatch, line):
    v, seen = verdict(monkeypatch, line)
    assert v.action == "confirm" and seen == []


@pytest.mark.parametrize("line", ["click 320 180", "scroll 320 180 0 -3", "drag 10 10 320 180"])
def test_a_pointer_line_into_an_excluded_app_is_denied(monkeypatch, line):
    v, _ = verdict(monkeypatch, line, displays=[PRIMARY], owner="outlook.exe")
    assert v.action == "deny"


def test_a_cropped_frame_maps_through_its_region(monkeypatch):
    meta = {"display": 1, "region": [100, 200, 640, 360]}
    v, seen = verdict(monkeypatch, "click 320 180", displays=[PRIMARY], meta=meta)
    assert v.action == "allow" and seen == [(420.5, 380.5)]


def test_a_second_display_with_a_negative_origin(monkeypatch):
    left = dict(id=2, width_pt=1280, height_pt=720, scale=1, origin=[-1280, 0])
    v, seen = verdict(monkeypatch, "click 0 0", displays=[PRIMARY, left], meta={"display": 2})
    assert v.action == "allow" and seen == [(-1279.0, 1.0)]
