"""Windows additions to the safety gate for the local CLI.

The gate asks before a press on a button named Send, Delete or Pay, but it
learns the name from the client's accessibility table, and the Windows CLI has
none. Without this a pixel click on Send runs unasked whenever the task text
has no risk word. Here UI Automation names what is under the click; a target
it cannot name asks, and a target in an excluded app is denied.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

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
        self.excluded = excluded
        self._owner = owner or (lambda x, y: exclude_win.exe_at_point(x, y))
        self._names = names

    async def assess(self, cmd, frame=None, context="", under="", targets=(), held=(), allow_fast=True):
        a = cmd.args
        points = []
        if frame is not None and frame.display is not None:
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
        verdict = await super().assess(cmd, frame, context, under, targets, held, allow_fast)
        if verdict.action == "allow":
            if unknown:
                return Verdict("confirm", "UI Automation cannot name what is under the pointer", verdict.risk)
            if cmd.verb in ("hold", "release") and a.get("key") == "mouse":
                return Verdict("confirm", "a mouse button press whose target is not checked on Windows", verdict.risk)
        return verdict
