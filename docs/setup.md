# Set up LinkedIn review

Use this guide for **text the user provides**. The review server has exactly two tools. `demo_linkedin_inbox` uses fictional examples. `review_linkedin_items` ranks supplied DMs and comments, explains the priority and suggests next steps. Your assistant writes the actual drafts in chat. The server doesn’t keep an inbox or read saved LinkedIn sessions.

## Instructions for a setup agent

1. Use the client the user is running. Check for its CLI (`codex` or `claude`), Git and [uv](https://docs.astral.sh/uv/getting-started/installation/). Use the official uv installation instructions if needed and authorized. uv can [manage Python](https://docs.astral.sh/uv/guides/install-python/) for the project. No separate Python install is normally needed.
2. Reuse a trusted checkout of [tpitre/linkedin-mcp](https://github.com/tpitre/linkedin-mcp) if available. Otherwise clone it into a persistent user-owned directory, such as `~/linkedin-mcp`. Avoid temporary folders, nested clones inside other projects and overwriting existing files. Run the matching command below from the project root.
3. Show the returned sample priorities and explain why Avery comes first. Report whether registration succeeded. On a conflict, leave the existing server alone. Never dump client configuration, secrets or private messages into chat. Do not set up live access, browsers, providers, credentials or scheduled jobs.
4. Ask the user to restart the client. In a fresh chat, run `demo_linkedin_inbox` on `linkedin-review` if it is available. Distinguish a passed local check from a verified connection in that chat. If the client cannot run local commands, give the appropriate manual step.

## Manual setup

With Git and [uv](https://docs.astral.sh/uv/getting-started/installation/) installed, open the folder you want to keep the project in. Skip the clone if you already have a checkout.

```sh
git clone https://github.com/tpitre/linkedin-mcp.git
cd linkedin-mcp
```

Run **one** command. uv installs the locked dependencies into this project. The setup script starts the server, checks its two tools and runs the sample before changing any client settings.

| Client | Command |
| --- | --- |
| [Codex](https://developers.openai.com/codex/mcp/) | `uv run --locked python scripts/setup.py codex` |
| [Claude Code](https://code.claude.com/docs/en/mcp) | `uv run --locked python scripts/setup.py claude` |
| Claude Desktop or another JSON-based stdio client | `uv run --locked python scripts/setup.py config` |
| Test without registering anything | `uv run --locked python scripts/setup.py check` |

Codex and Claude Code use their own CLI to register a **user-level** server. For JSON clients, merge the generated `linkedin-review` entry into the existing `mcpServers` object in the client’s settings. Keep any other entries. The generated command already includes the absolute path.

Restart the client. In a new chat, ask it to **run `demo_linkedin_inbox` and show who needs a reply**. Expect Avery, Sam and Riley in that order. Then supply text you’re permitted to share. Avoid secrets and redact identifying details as needed.

## Common fixes

- **No CLI on PATH.** Use the command-line version of [Codex](https://developers.openai.com/codex/cli/) or [Claude Code](https://code.claude.com/docs/en/quickstart) for automatic registration. The `claude` command targets Claude Code. For Claude Desktop use `config`.
- **Existing entry.** The installer reuses matching settings and stops on conflicts. Compare the entry in the client with `config` locally. Never replace the entire client configuration.
- **Server missing after restart.** Confirm `linkedin-review` is enabled in your client. Try the `check` command from the original project folder. The client runs the Python interpreter in that folder’s `.venv`. If you moved it, remove the old registration and rerun setup from the new location.
- **Remove review-only access.** Use `codex mcp remove linkedin-review` or `claude mcp remove --scope user linkedin-review`. For JSON clients remove just that entry.

For live reads or publishing, see [connecting an account](connected.md). The full server uses the separate name `linkedin`. Adding it won't restrict what your other tools can do.
