"""MCP registration stays local and does not print or replace client settings."""

import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from linkedin_mcp.cli.registration import Client, register

NAME = "linkedin-review"
COMMAND = ["/a path/with $(spaces)/python", "-I", "-m", "linkedin_mcp.review"]
STDIO = {"type": "stdio", "command": COMMAND[0], "args": COMMAND[1:]}


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    (tmp_path / "claude").mkdir()
    run = Mock(return_value=subprocess.CompletedProcess([], 0, b"[]"))
    monkeypatch.setattr(subprocess, "run", run)
    return run


@pytest.mark.parametrize("client", ["codex", "claude"])
def test_register_passes_exact_arguments(client: Client, cli: Mock) -> None:
    cli.return_value.stdout = b'[{"name":"other"}]'
    assert NAME in register(client, NAME, COMMAND)
    calls = [call.args[0] for call in cli.call_args_list]
    if client == "codex":
        assert calls == [
            ["codex", "mcp", "list", "--json"],
            ["codex", "mcp", "add", NAME, "--", *COMMAND],
        ]
    else:
        assert calls == [
            [
                "claude",
                "mcp",
                "add",
                "--scope",
                "user",
                "--transport",
                "stdio",
                NAME,
                "--",
                *COMMAND,
            ]
        ]
    for call in cli.call_args_list:
        assert not call.kwargs.get("shell")
        assert call.kwargs["timeout"] > 0
        assert call.kwargs["stderr"] == subprocess.DEVNULL


@pytest.mark.parametrize("client", ["codex", "claude"])
def test_reuse_exact_command_and_refuse_mode_change(
    client: Client, cli: Mock, tmp_path: Path
) -> None:
    existing = {"name": NAME, "enabled": True, "transport": {**STDIO, "env": None, "env_vars": []}}
    cli.return_value.stdout = json.dumps([existing]).encode()
    config = tmp_path / "claude" / ".claude.json"
    config.write_text(json.dumps({"mcpServers": {NAME: {**STDIO, "env": {}}}}))
    assert "already registered" in register(client, NAME, COMMAND)
    with pytest.raises(RuntimeError, match="already exists"):
        register(client, NAME, [*COMMAND[:-1], "linkedin_mcp.main"])
    if client == "claude":
        cli.assert_not_called()
    else:
        assert [call.args[0] for call in cli.call_args_list] == [
            ["codex", "mcp", "list", "--json"]
        ] * 2


@pytest.mark.parametrize(
    "stdout",
    [
        b"invalid JSON",
        b"{}",
        b"[{}]",
        b'[{"name":"linkedin-review","enabled":true,"transport":null}]',
        json.dumps([{"name": NAME, "enabled": False, "transport": STDIO}]).encode(),
        json.dumps(
            [{"name": NAME, "enabled": True, "transport": {**STDIO, "env": {"TOKEN": "private"}}}]
        ).encode(),
    ],
)
def test_ambiguous_or_custom_codex_entry_is_never_replaced(cli: Mock, stdout: bytes) -> None:
    cli.return_value.stdout = stdout
    with pytest.raises(RuntimeError) as error:
        register("codex", NAME, COMMAND)
    assert "private" not in str(error.value)
    cli.assert_called_once()
    assert cli.call_args.args[0] == ["codex", "mcp", "list", "--json"]


def test_invalid_claude_settings_fail_closed(
    cli: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    (tmp_path / ".claude.json").write_text("private")
    with pytest.raises(RuntimeError, match="Could not read") as error:
        register("claude", NAME, COMMAND)
    assert "private" not in str(error.value)
    cli.assert_not_called()


@pytest.mark.parametrize(
    ("failure", "guidance"),
    [
        (FileNotFoundError("private"), "PATH"),
        (subprocess.TimeoutExpired("private", 30), "timed out"),
        (subprocess.CompletedProcess([], 1, b"private", "Error de registro privado"), "settings"),
    ],
)
def test_client_failures_are_actionable_and_private(
    cli: Mock, failure: object, guidance: str, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.side_effect = [failure]
    with pytest.raises(RuntimeError, match=guidance) as error:
        register("codex", NAME, COMMAND)
    cli.assert_called_once()
    assert "priv" not in str(error.value)
    assert capsys.readouterr() == ("", "")
