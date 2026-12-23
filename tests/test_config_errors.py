import json

import pytest

from nemo import config
from nemo.cli import main


def test_optional_default_config_files_may_be_absent(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "absent.toml"])
    assert isinstance(config.load_config(), config.Config)


@pytest.mark.parametrize("kind", ["missing", "directory", "malformed"])
def test_doctor_reports_explicit_config_errors_before_checking_permissions(kind, tmp_path, monkeypatch, capsys):
    path = tmp_path / "nemo.toml"
    if kind == "directory":
        path.mkdir()
    elif kind == "malformed":
        path.write_text("provider = [", encoding="utf-8")

    def unexpected_permission_check():
        pytest.fail("an invalid explicit config must stop before permission checks")

    monkeypatch.setattr("nemo.cli._perm_checks", unexpected_permission_check)
    assert main(["doctor", "--config", str(path)]) == 2
    captured = capsys.readouterr()
    assert str(path) in captured.err
    assert "config" in captured.err.lower()
    assert captured.out == ""


def test_explicit_config_expands_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("NEMO_MAX_TURNS", raising=False)
    (tmp_path / "nemo-test.toml").write_text("max_turns = 29\n", encoding="utf-8")
    assert config.load_config("~/nemo-test.toml").max_turns == 29


@pytest.mark.parametrize(
    ("env_name", "bad_value", "expected"),
    [
        ("NEMO_FPS", "four", "must be a number"),
        ("NEMO_FPS", "", "must be a number"),
        ("NEMO_FPS", "nan", "must be a finite number"),
        ("NEMO_FPS", "inf", "must be a finite number"),
        ("NEMO_MAX_TURNS", "abc", "must be an integer"),
        ("NEMO_MAX_TURNS", "", "must be an integer"),
        ("NEMO_MAX_TURNS", "3.5", "must be an integer"),
        ("NEMO_POINTER_MAX_PRESSES", "notanint", "must be an integer"),
        ("NEMO_POINTER_MAX_SECONDS", "soon", "must be a number"),
    ],
)
def test_invalid_numeric_env_raises_config_error(env_name, bad_value, expected, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "absent.toml"])
    monkeypatch.setenv(env_name, bad_value)
    with pytest.raises(config.ConfigError, match=f"{env_name} {expected}"):
        config.load_config()


@pytest.mark.parametrize("argv", [["doctor"], ["run", "--dry-run", "--text", "hi"], ["serve"]])
def test_cli_exits_2_on_invalid_numeric_env(argv, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "absent.toml"])
    monkeypatch.setenv("NEMO_FPS", "four")
    assert main(argv) == 2
    captured = capsys.readouterr()
    assert "error: NEMO_FPS must be a number" in captured.err
    assert captured.out == ""


def test_valid_numeric_env_overrides_load(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "absent.toml"])
    monkeypatch.setenv("NEMO_FPS", "4.5")
    monkeypatch.setenv("NEMO_MAX_TURNS", "12")
    cfg = config.load_config()
    assert cfg.fps == 4.5
    assert cfg.max_turns == 12


@pytest.mark.parametrize(
    ("env", "value"),
    [
        ("NEMO_MAX_TURNS", "abc"),
        ("NEMO_FPS", "fast"),
        ("NEMO_DISPLAY", "main"),
    ],
)
def test_invalid_env_var_raises_config_error(env, value, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "absent.toml"])
    monkeypatch.setenv(env, value)
    with pytest.raises(config.ConfigError, match=env):
        config.load_config()


def test_cli_reports_invalid_env_var_cleanly(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "absent.toml"])
    monkeypatch.setenv("NEMO_MAX_TURNS", "abc")

    assert main(["doctor"]) == 2
    captured = capsys.readouterr()
    assert "NEMO_MAX_TURNS" in captured.err
    assert captured.out == ""

    assert main(["notes", "--json"]) == 2
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert "NEMO_MAX_TURNS" in payload["error"]
