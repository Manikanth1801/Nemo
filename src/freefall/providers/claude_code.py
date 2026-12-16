"""Claude plan provider: plans through the user's own Claude Code CLI.

`claude-code:<model>` (for example `claude-code:haiku`) runs the `claude` CLI
the user already installed and signed in with, headless, as a text and vision
completion. No API key.

The screen content in the prompt is untrusted, so each turn runs:

- with no built-in tools (`--tools ""`), no MCP servers, hooks, plugins,
  skills, CLAUDE.md or user/project settings, and nothing saved. The CLI's
  `init` event must report no tools and no MCP servers, or the step fails.
- in a fresh empty folder, with a trimmed environment (no API keys).
- with every "@" in the prompt replaced by U+FF20. Claude Code attaches the
  file behind an "@path" mention to the prompt by itself, without any tool,
  so text on screen could otherwise read files. Replies are mapped back.

Screenshots go inline as base64 image blocks on stdin, never to disk.

A process serves one turn and is then killed with its children. Starting the
CLI takes seconds, so after a turn the next process is started ahead of time
and waits on stdin.

There is no `cursor-agent:` provider: cursor-agent's headless mode has shell
and file tools and no supported way to turn them off.
"""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, AsyncIterator, Sequence

from . import chatgpt
from .base import Delta, Frame, Message, ProviderError, StreamTiming, ToolSpec

WINDOWS = sys.platform == "win32"

LOCKDOWN_FLAGS = (
    "-p",
    "--input-format", "stream-json",
    "--output-format", "stream-json",
    "--verbose",
    "--include-partial-messages",
    "--tools", "",
    "--safe-mode",
    "--restricted",
    "--setting-sources", "",
    "--strict-mcp-config",
    "--disable-slash-commands",
    "--no-chrome",
    "--no-session-persistence",
    "--permission-prompts", "none",
)  # fmt: skip

MENTION, MASKED = "@", "\uff20"
SPARE_TTL_S = 120.0
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\[\]-]*$")

INSTALL_HINT = (
    "Freefall could not find the Claude Code CLI. Install it yourself, sign in with `claude auth login`, "
    "or set claude_code_bin / FREEFALL_CLAUDE_CODE_BIN to its absolute path."
)


def _trusted(path: str) -> str | None:
    if not WINDOWS:
        return chatgpt.trusted_executable(path)
    # Only a native .exe: a .cmd or .bat shim would run through cmd.exe, which re-parses arguments.
    p = Path(path)
    return str(p) if p.is_absolute() and p.suffix.lower() == ".exe" and p.is_file() else None


def find_claude(config: Any = None, env: dict[str, str] | None = None, home: Path | None = None) -> str | None:
    """Absolute path to the `claude` CLI, or None. An explicit path is the only
    candidate when set. Otherwise ~/.local/bin, then absolute PATH folders
    other than the current folder."""
    env = dict(os.environ) if env is None else env
    explicit = (getattr(config, "claude_code_bin", "") or env.get("FREEFALL_CLAUDE_CODE_BIN") or "").strip()
    if explicit:
        p = os.path.expanduser(explicit)
        return _trusted(p) if os.path.isabs(p) else None
    name = "claude.exe" if WINDOWS else "claude"
    home = home or Path.home()
    folders = [str(home / ".local" / "bin")] if WINDOWS else chatgpt._candidate_dirs(home)
    path = env.get("PATH") or env.get("Path") or ""
    for folder in [*folders, *chatgpt._path_dirs({"PATH": path})]:
        found = _trusted(os.path.join(folder, name))
        if found:
            return found
    return None


_ENV_KEEP = {
    "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "TERM",
    "USERPROFILE", "USERNAME", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP",
    "CLAUDE_CONFIG_DIR", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "ALL_PROXY", "__CF_USER_TEXT_ENCODING",
}  # fmt: skip


def child_env(claude: str, env: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ) if env is None else env
    out = {k: v for k, v in env.items() if k.upper() in _ENV_KEEP or k.startswith("LC_")}
    if WINDOWS:
        root = env.get("SYSTEMROOT") or env.get("SystemRoot") or r"C:\Windows"
        system = [os.path.join(root, "System32"), root]
    else:
        system = chatgpt._SYSTEM_PATH
    out["PATH"] = os.pathsep.join([os.path.dirname(claude), *system])
    out["MAX_THINKING_TOKENS"] = "0"
    out["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    return out


def _kill_tree(pid: int) -> None:
    try:
        if WINDOWS:
            taskkill = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "taskkill.exe")
            subprocess.run(
                [taskkill, "/T", "/F", "/PID", str(pid)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            os.killpg(pid, signal.SIGKILL)  # the child leads its own session
    except (OSError, subprocess.SubprocessError):
        pass


_LIVE: set[_Child] = set()


@atexit.register
def _kill_leftovers() -> None:
    for child in list(_LIVE):
        child.discard()


class _Child:
    """One locked-down `claude` process and its private folder: the system
    prompt file next to an empty working folder."""

    def __init__(self, proc: asyncio.subprocess.Process, root: str):
        self.proc, self.root = proc, root
        self.loop = asyncio.get_running_loop()
        _LIVE.add(self)

    @classmethod
    async def spawn(cls, claude: str, model: str, system: str) -> _Child:
        root = tempfile.mkdtemp(prefix="freefall-claude-")
        cwd = os.path.join(root, "cwd")
        os.mkdir(cwd)
        system_file = os.path.join(root, "system.txt")
        Path(system_file).write_text(system, encoding="utf-8")
        argv = [claude, *LOCKDOWN_FLAGS, "--model", model, "--system-prompt-file", system_file]
        kwargs: dict[str, Any] = (
            {"creationflags": subprocess.CREATE_NO_WINDOW} if WINDOWS else {"start_new_session": True}
        )
        try:
            with open(os.path.join(root, "stderr.txt"), "wb") as err:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    cwd=cwd,
                    env=child_env(claude),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=err,
                    limit=32 * 1024 * 1024,
                    **kwargs,
                )
        except BaseException as exc:
            shutil.rmtree(root, ignore_errors=True)
            if isinstance(exc, OSError):
                raise ProviderError(f"could not start the Claude Code CLI ({exc.strerror or exc})") from exc
            raise
        return cls(proc, root)

    def stderr_tail(self) -> str:
        try:
            return Path(self.root, "stderr.txt").read_text("utf-8", "replace").strip()[-300:]
        except OSError:
            return ""

    def discard(self) -> None:
        _LIVE.discard(self)
        if self.proc.returncode is None:
            _kill_tree(self.proc.pid)
        root = self.root

        def remove(tries: int = 10) -> None:
            # Windows keeps the working folder locked until the process is gone.
            shutil.rmtree(root, ignore_errors=True)
            if tries and os.path.exists(root) and not self.loop.is_closed():
                self.loop.call_later(0.3, remove, tries - 1)

        remove()


def build_input(messages: Sequence[Message], images: Sequence[Frame]) -> tuple[str, bytes]:
    """(system prompt, one stream-json user message). The user message has no ASCII "@"."""
    system = "\n\n".join(m.content for m in messages if m.role == "system" and m.content)
    convo = [m for m in messages if m.role != "system" and m.content]
    if len(convo) == 1:
        text = convo[0].content
    else:
        text = "\n\n".join(f"[{m.role}]\n{m.content}" for m in convo)
    text = (text or "Look at the screen and choose the next commands.").replace(MENTION, MASKED)
    content: list[dict] = [
        {"type": "image", "source": {"type": "base64", "media_type": f.mime, "data": f.b64()}} for f in images
    ]
    content.append({"type": "text", "text": text})
    line = json.dumps({"type": "user", "message": {"role": "user", "content": content}})
    return system or "You are a helpful assistant.", line.encode() + b"\n"


class ClaudeCodeProvider:
    """Plans with the user's Claude plan through their own Claude Code CLI."""

    supports_images = True
    supports_audio_in = False
    coordinate_space = "pixels"

    def __init__(self, model: str, *, claude_bin: str | None = None, turn_timeout_s: float = 90.0):
        if not _MODEL.match(model):
            raise ValueError(f"claude-code model {model!r} is not a model name, e.g. claude-code:haiku")
        self.model = model
        self.name = f"claude-code:{model}"
        self.claude_bin = claude_bin
        self.turn_timeout_s = turn_timeout_s
        self.timing = StreamTiming()
        self._spare: tuple[str, _Child, asyncio.TimerHandle] | None = None
        self._prespawn: asyncio.Task | None = None

    def _take_spare(self, system: str) -> _Child | None:
        if self._spare is None:
            return None
        (key, child, timer), self._spare = self._spare, None
        timer.cancel()
        if key == system and child.loop is asyncio.get_running_loop() and child.proc.returncode is None:
            return child
        child.discard()
        return None

    def _expire(self, child: _Child) -> None:
        if self._spare is not None and self._spare[1] is child:
            self._spare = None
            child.discard()

    async def _make_spare(self, system: str) -> None:
        assert self.claude_bin
        try:
            child = await _Child.spawn(self.claude_bin, self.model, system)
        except ProviderError:
            return  # the next turn starts its own process and reports the error
        if self._spare is not None:
            child.discard()
            return
        self._spare = (system, child, child.loop.call_later(SPARE_TTL_S, self._expire, child))

    async def close(self) -> None:
        if self._prespawn is not None:
            await asyncio.gather(self._prespawn, return_exceptions=True)
        if self._spare is not None:
            self._expire(self._spare[1])

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        self.timing = StreamTiming()
        if not self.claude_bin:
            raise ProviderError(INSTALL_HINT)
        system, line = build_input(messages, images)
        child = self._take_spare(system) or await _Child.spawn(self.claude_bin, self.model, system)
        proc = child.proc
        assert proc.stdin and proc.stdout
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.turn_timeout_s
        locked = False
        attempt, offset = -1, 0
        try:
            try:
                async with asyncio.timeout_at(deadline):
                    proc.stdin.write(line)
                    await proc.stdin.drain()
                proc.stdin.close()
            except ConnectionError as exc:
                raise ProviderError(f"the Claude Code CLI closed its input: {child.stderr_tail()}") from exc
            while True:
                if deadline - loop.time() <= 0:
                    raise TimeoutError
                # A deadline per read, never around a yield (see chatgpt.py).
                async with asyncio.timeout_at(deadline):
                    raw = await proc.stdout.readline()
                if not raw:
                    raise ProviderError(f"the Claude Code CLI stopped without a result: {child.stderr_tail()}")
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                if kind == "system" and event.get("subtype") == "init":
                    if event.get("tools") != [] or event.get("mcp_servers") != []:
                        raise ProviderError(
                            "the Claude Code CLI started with tools or MCP servers on, so Freefall stopped it"
                        )
                    locked = True
                    self.timing.mark_headers()
                elif kind == "stream_event":
                    ev = event.get("event") or {}
                    ev_type = ev.get("type")
                    if ev_type == "message_start":
                        # A second message is the CLI retrying: the reply starts over.
                        attempt, offset = attempt + 1, 0
                    elif ev_type == "content_block_start":
                        block = (ev.get("content_block") or {}).get("type")
                        if block not in ("text", "thinking", "redacted_thinking"):
                            raise ProviderError(
                                f"Claude Code started a {block} step, which Freefall does not allow; the step was stopped"
                            )
                    elif ev_type == "content_block_delta":
                        delta = ev.get("delta") or {}
                        text = delta.get("text") if delta.get("type") == "text_delta" else None
                        if text:
                            if not locked:
                                raise ProviderError(
                                    "the Claude Code CLI did not confirm that its tools are off, so Freefall stopped it"
                                )
                            text = text.replace(MASKED, MENTION)
                            self.timing.mark_token()
                            yield Delta(text, offset, max(attempt, 0))
                            offset += len(text)
                elif kind == "result":
                    usage = event.get("usage") or {}
                    self.timing.input_tokens = usage.get("input_tokens")
                    self.timing.output_tokens = usage.get("output_tokens")
                    if event.get("is_error") or event.get("subtype") != "success":
                        detail = str(event.get("result") or event.get("subtype") or "unknown error")[:300]
                        raise ProviderError(f"Claude Code error: {detail}")
                    break
            self._prespawn = asyncio.create_task(self._make_spare(system))
        except TimeoutError as exc:
            raise ProviderError(f"the Claude Code turn took longer than {self.turn_timeout_s:.0f} s") from exc
        finally:
            child.discard()
            self.timing.mark_done()


def create(model: str, config: Any) -> ClaudeCodeProvider:
    return ClaudeCodeProvider(model, claude_bin=find_claude(config))
