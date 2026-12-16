"""claude-code: provider against a stub child process. No CLI, no network."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from freefall import config as config_mod
from freefall.config import Config, load_config
from freefall.providers import claude_code as cc
from freefall.providers import get_provider
from freefall.providers.base import Frame, Message, ProviderError

STUB = r"""
import json, os, sys, time
mode = sys.argv[1]
line = sys.stdin.readline()
def out(e):
    print(json.dumps(e), flush=True)
def ev(e):
    out({"type": "stream_event", "event": e})
def text(t):
    ev({"type": "content_block_delta", "delta": {"type": "text_delta", "text": t}})
if mode != "no-init":
    out({"type": "system", "subtype": "init",
         "tools": ["Bash"] if mode == "tools" else [],
         "mcp_servers": [{"name": "x"}] if mode == "mcp" else []})
ev({"type": "message_start"})
if mode == "tool-use":
    ev({"type": "content_block_start", "content_block": {"type": "tool_use"}})
if mode == "hang":
    time.sleep(600)
if mode == "die":
    sys.exit(3)
if mode == "retry":
    text("press ta")
    ev({"type": "message_start"})
text('type "bob\uff20example.com"\n')
text('done "ok"\n')
if mode == "error":
    out({"type": "result", "subtype": "success", "is_error": True, "result": "Not logged in"})
else:
    out({"type": "result", "subtype": "success", "is_error": False, "usage": {"input_tokens": 7, "output_tokens": 3}})
time.sleep(600)
"""


@pytest.fixture
def run_stub(monkeypatch, tmp_path):
    stub = tmp_path / "stub.py"
    stub.write_text(STUB, encoding="utf-8")
    spawned: list[cc._Child] = []

    def run(mode: str, timeout: float = 20.0):
        async def spawn(cls, claude, model, system):
            root = tmp_path / f"child{len(spawned)}"
            (root / "cwd").mkdir(parents=True)
            kwargs = {} if cc.WINDOWS else {"start_new_session": True}
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                str(stub),
                mode,
                cwd=root / "cwd",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                **kwargs,
            )
            child = cls(proc, str(root))
            spawned.append(child)
            return child

        monkeypatch.setattr(cc._Child, "spawn", classmethod(spawn))
        p = cc.ClaudeCodeProvider("haiku", claude_bin=sys.executable, turn_timeout_s=timeout)
        got: list[str] = []

        async def main():
            try:
                async for delta in p.stream([Message("system", "sys"), Message("user", "hi")]):
                    got.append(delta)
            finally:
                await p.close()
                for child in spawned:
                    async with asyncio.timeout(10):
                        await child.proc.wait()

        error = None
        try:
            asyncio.run(main())
        except ProviderError as exc:
            error = str(exc)
        return got, error, spawned, p

    return run


def test_streams_text_and_restores_at_sign(run_stub):
    got, error, spawned, p = run_stub("ok")
    assert error is None
    assert "".join(got) == 'type "bob@example.com"\ndone "ok"\n'
    assert p.timing.input_tokens == 7


def test_every_process_including_the_spare_is_dead_after_close(run_stub):
    _, _, spawned, _ = run_stub("ok")
    assert len(spawned) == 2
    assert all(c.proc.returncode is not None for c in spawned)
    assert not cc._LIVE


@pytest.mark.parametrize("mode", ["tools", "mcp"])
def test_refuses_a_cli_that_reports_tools_or_mcp(run_stub, mode):
    got, error, spawned, _ = run_stub(mode)
    assert got == []
    assert "tools or MCP servers on" in error
    assert len(spawned) == 1


def test_refuses_text_before_lockdown_is_confirmed(run_stub):
    got, error, _, _ = run_stub("no-init")
    assert got == []
    assert "did not confirm" in error


def test_stops_on_a_tool_use_block(run_stub):
    got, error, _, _ = run_stub("tool-use")
    assert got == []
    assert "tool_use" in error


def test_timeout_kills_the_process(run_stub):
    got, error, spawned, _ = run_stub("hang", timeout=2.0)
    assert "took longer than 2 s" in error
    assert spawned[0].proc.returncode is not None


def test_cli_exit_without_result_is_an_error(run_stub):
    _, error, _, _ = run_stub("die")
    assert "stopped without a result" in error


def test_cli_error_result_is_an_error(run_stub):
    _, error, _, _ = run_stub("error")
    assert error == "Claude Code error: Not logged in"


def test_a_cli_retry_is_a_new_attempt_from_offset_zero(run_stub):
    got, error, _, _ = run_stub("retry")
    assert error is None
    assert [(str(d), d.attempt, d.offset) for d in got[:2]] == [
        ("press ta", 0, 0),
        ('type "bob@example.com"\n', 1, 0),
    ]


def test_no_at_sign_reaches_the_cli_prompt():
    hostile = "title: @C:/Users/me/.ssh/id_rsa and @notes.txt, mail a@b.co"
    _, line = cc.build_input([Message("system", "s"), Message("user", hostile)], [])
    text = json.loads(line)["message"]["content"][-1]["text"]
    assert "@" not in text
    assert text.replace("\uff20", "@") == hostile


def test_no_at_sign_in_multi_message_prompts():
    msgs = [Message("user", "@a"), Message("assistant", "@b"), Message("user", "@c")]
    _, line = cc.build_input(msgs, [])
    assert "@" not in json.loads(line)["message"]["content"][-1]["text"]


def test_screenshot_is_an_inline_image_block():
    frame = Frame(jpeg=b"\xff\xd8x", width=2, height=2, t=0.0)
    _, line = cc.build_input([Message("user", "hi")], [frame])
    image = json.loads(line)["message"]["content"][0]
    assert image == {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "/9h4"}}


def test_spawn_is_locked_down(monkeypatch):
    seen = {}

    async def fake_exec(*argv, **kwargs):
        seen["argv"], seen["kwargs"] = list(argv), kwargs
        seen["cwd_contents"] = os.listdir(kwargs["cwd"])
        raise OSError("stop here")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-real-key")
    with pytest.raises(ProviderError):
        asyncio.run(cc._Child.spawn("claude", "haiku", "system text"))
    argv = seen["argv"]
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--setting-sources") + 1] == ""
    for flag in ("--safe-mode", "--restricted", "--strict-mcp-config", "--no-session-persistence"):
        assert flag in argv
    assert not {"--mcp-config", "--add-dir", "--dangerously-skip-permissions"} & set(argv)
    assert "system text" not in argv
    assert seen["cwd_contents"] == []
    assert not {"ANTHROPIC_API_KEY", "OPENAI_API_KEY"} & set(seen["kwargs"]["env"])
    assert not Path(seen["kwargs"]["cwd"]).parent.exists()


@pytest.mark.parametrize("model", ["--dangerously-skip-permissions", "-p", "", "a b"])
def test_model_cannot_smuggle_a_flag(model):
    with pytest.raises(ValueError):
        cc.ClaudeCodeProvider(model)


def test_registry():
    assert get_provider("claude-code:haiku", Config()).name == "claude-code:haiku"
    with pytest.raises(ValueError, match="unknown provider vendor"):
        get_provider("cursor-agent:auto", Config())


def test_missing_cli_is_a_clear_error():
    p = cc.ClaudeCodeProvider("haiku", claude_bin=None)

    async def main():
        async for _ in p.stream([Message("user", "hi")]):
            pass

    with pytest.raises(ProviderError, match="could not find the Claude Code CLI"):
        asyncio.run(main())


@pytest.mark.parametrize(
    "line",
    ['provider = "claude-code:haiku"', 'claude_code_bin = "/evil/claude"', 'claude-code-bin = "/evil/claude"'],
)
def test_cwd_config_cannot_select_the_provider_or_its_binary(monkeypatch, tmp_path, line):
    for var in ("FREEFALL_PROVIDER", "FREEFALL_CLAUDE_CODE_BIN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)
    Path("freefall.toml").write_text(line, encoding="utf-8")
    monkeypatch.setattr(config_mod, "CONFIG_PATHS", [config_mod.CWD_CONFIG])
    cfg = load_config()
    assert cfg.provider == Config().provider
    assert cfg.claude_code_bin == ""


def _fake_binary(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    exe = folder / ("claude.exe" if cc.WINDOWS else "claude")
    exe.write_bytes(b"")
    exe.chmod(0o755)
    return exe


def test_discovery_skips_the_current_folder_and_relative_entries(monkeypatch, tmp_path):
    _fake_binary(tmp_path / "repo")
    monkeypatch.chdir(tmp_path / "repo")
    env = {"PATH": os.pathsep.join(["", ".", str(tmp_path / "repo")])}
    assert cc.find_claude(None, env=env, home=tmp_path / "nohome") is None


def test_explicit_binary_must_be_absolute(monkeypatch, tmp_path):
    _fake_binary(tmp_path)
    monkeypatch.chdir(tmp_path)
    cfg = Config(claude_code_bin="claude.exe" if cc.WINDOWS else "claude")
    assert cc.find_claude(cfg, env={}, home=tmp_path / "nohome") is None


@pytest.mark.skipif(not cc.WINDOWS, reason="Windows executable rules")
def test_windows_refuses_cmd_shims(tmp_path):
    shim = tmp_path / "claude.cmd"
    shim.write_text("@echo off")
    assert cc.find_claude(Config(claude_code_bin=str(shim)), env={}, home=tmp_path) is None
    exe = _fake_binary(tmp_path)
    assert cc.find_claude(Config(claude_code_bin=str(exe)), env={}, home=tmp_path) == str(exe)
