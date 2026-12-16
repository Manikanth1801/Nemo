"""Windows additions to the safety gate, for the local CLI and the server.

The gate asks before a press on a button named Send, Delete or Pay, but it
learns the name from the client's accessibility table, and a Windows client
usually sends none. Without this a pixel click on Send runs unasked whenever the task text
has no risk word. Here UI Automation names what is under the click; a target
it cannot name asks, and a target in an excluded app is denied.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Awaitable, Callable

from ..act.mapping import Mapping
from ..capture import exclude_win
from .gate import SafetyGate, Verdict

PROBE_TIMEOUT_S = 5.0
_worker: ThreadPoolExecutor | None = None
_uia = None


def _names_at(x: int, y: int) -> list[str]:
    """`button "Send"` for the element at a point and its close ancestors.
    Runs on the single UI Automation thread."""
    global _uia
    import comtypes
    import comtypes.client

    if _uia is None:
        comtypes.CoInitialize()
        comtypes.client.GetModule("UIAutomationCore.dll")
        from comtypes.gen.UIAutomationClient import CUIAutomation, IUIAutomation

        _uia = comtypes.client.CreateObject(CUIAutomation, interface=IUIAutomation)
    from comtypes.gen.UIAutomationClient import tagPOINT

    el = _uia.ElementFromPoint(tagPOINT(x, y))
    walker = _uia.ControlViewWalker
    out = []
    for _ in range(3):
        if not el:
            break
        kind = el.CurrentLocalizedControlType or "element"
        if kind in ("window", "pane", "document"):
            break  # a container's title says nothing about the button under the pointer
        name = " ".join((el.CurrentName or "").split())[:80]
        if name:
            out.append(f'{kind} "{name}"')
        el = walker.GetParentElement(el)
    return out


async def probe(x: int, y: int) -> list[str]:
    global _worker
    if _worker is None:
        _worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="freefall-uia")
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_S):
            return await asyncio.get_running_loop().run_in_executor(_worker, _names_at, x, y)
    except Exception:
        return []


class WindowsTargets:
    """What a pointer line lands on, read from this desktop: the app that owns
    the window under each point (an excluded app denies) and the UI Automation
    names there (an unnamed target asks). Shared by the CLI gate and the
    server's WireGate, since a client only talks to a brain on its own machine.

    `frame.display` places the frame on the desktop. Without it no point can
    be checked, so a click, drag or scroll asks instead of running unchecked."""

    def __init__(
        self,
        excluded: frozenset[str],
        owner: Callable[[float, float], str] | None = None,
        names=probe,
    ):
        self.excluded = excluded
        self._owner = owner or (lambda x, y: exclude_win.exe_at_point(x, y))
        self._names = names

    async def assess(self, cmd, frame, under: str, base: Callable[[str], Awaitable[Verdict]]) -> Verdict:
        """`base(under)` is the platform-neutral gate's verdict for `under`."""
        a = cmd.args
        placed = frame is not None and frame.display is not None
        points = []
        if placed:
            mapping = Mapping.for_frame(frame)
            if cmd.verb in ("click", "double", "scroll", "move") and "x" in a:
                points = [mapping.to_global(a["x"], a["y"])]
            elif cmd.verb == "drag":
                points = [mapping.to_global(a["x1"], a["y1"]), mapping.to_global(a["x2"], a["y2"])]
        for x, y in points:
            if exclude_win.is_excluded(self._owner(x, y), self.excluded):
                return Verdict("deny", "the target is a window of an app excluded from Freefall")

        unknown = False
        if cmd.verb in ("click", "double", "drag") and not under:
            found = await self._names(round(points[-1][0]), round(points[-1][1])) if points else []
            under = "; ".join(found)
            unknown = not found
        verdict = await base(under)
        if verdict.action != "allow":
            return verdict
        # replace keeps the score's backend and timing: the brain's report
        # formats decision_ms whenever a risk score is set.
        if unknown:
            return replace(verdict, action="confirm", reason="UI Automation cannot name what is under the pointer")
        if cmd.verb == "scroll" and "x" in a and not placed:
            return replace(verdict, action="confirm", reason="where the scroll lands on screen is unknown")
        if cmd.verb in ("hold", "release") and a.get("key") == "mouse":
            return replace(
                verdict, action="confirm", reason="a mouse button press whose target is not checked on Windows"
            )
        return verdict


class WindowsSafetyGate(SafetyGate):
    def __init__(
        self,
        *args,
        excluded: frozenset[str],
        owner: Callable[[float, float], str] | None = None,
        names=probe,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.targets = WindowsTargets(excluded, owner, names)

    async def assess(self, cmd, frame=None, context="", under="", **kw):
        async def base(found):
            return await SafetyGate.assess(self, cmd, frame, context, under=found, **kw)

        return await self.targets.assess(cmd, frame, under, base)
