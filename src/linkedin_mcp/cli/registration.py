"""Register a local stdio server without replacing an existing MCP entry."""

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Literal

Client = Literal["codex", "claude"]


def _run(client: Client, *args: str) -> bytes:
    try:
        result = subprocess.run(
            [client, "mcp", *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
    except OSError:
        raise RuntimeError(f"Could not run {client}. Check that its CLI is on PATH.") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{client} timed out. Check its MCP settings before retrying.") from None
    if result.returncode:
        # CLI output can include credentials from unrelated servers.
        raise RuntimeError(
            f"{client} mcp {args[0]} failed. Check the CLI version and existing MCP settings."
        )
    return result.stdout


def _codex_servers() -> dict[str, object]:
    # Codex add can replace a server. Only a valid list can prove the name is free.
    servers = json.loads(_run("codex", "list", "--json"))
    if not isinstance(servers, list):
        raise ValueError
    found = {}
    for server in servers:
        if not isinstance(server, dict):
            raise ValueError
        name = server.get("name")
        if not isinstance(name, str) or not name or name in found:
            raise ValueError
        found[name] = server.get("transport") if server.get("enabled") is True else None
    return found


def _claude_servers() -> dict[str, object]:
    # Claude get/list may launch servers. Inspect its user-scope registration.
    directory = os.environ.get("CLAUDE_CONFIG_DIR")
    config = (Path(directory) if directory else Path.home()) / ".claude.json"
    try:
        data = json.loads(config.read_bytes())
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError
    servers = data.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError
    return servers


def register(client: Client, name: str, command: list[str]) -> str:
    """Add a user-level server or reuse an identical, enabled stdio command."""
    if client not in ("codex", "claude") or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", name):
        raise RuntimeError("Invalid MCP client or server name.")
    if not command or not command[0]:
        raise RuntimeError("Missing MCP server command.")
    try:
        servers = _codex_servers() if client == "codex" else _claude_servers()
    except (OSError, ValueError, RecursionError):
        raise RuntimeError(
            f"Could not read {client} MCP settings. Check the configuration before retrying."
        ) from None
    if name in servers:
        existing = servers[name]
        if (
            isinstance(existing, dict)
            and existing.get("type") == "stdio"
            and existing.get("command") == command[0]
            and existing.get("args") == command[1:]
            and not any(existing.get(key) for key in ("env", "env_vars", "cwd", "disabled"))
        ):
            return f"{name} is already registered in {client}."
        raise RuntimeError(
            f"{name} already exists in {client} with different settings. "
            "Review the existing entry before retrying."
        )
    options = ["--scope", "user", "--transport", "stdio"] if client == "claude" else []
    _run(client, "add", *options, name, "--", *command)
    return f"Registered {name} in {client}."
