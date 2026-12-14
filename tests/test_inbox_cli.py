"""Exercise the foreground inbox against a local database without an account."""

import io
import json
import sys
from importlib import import_module
from unittest.mock import AsyncMock, Mock

import pytest

from linkedin_mcp.cli import inbox
from linkedin_mcp.config.settings import Settings

lifespan = import_module("linkedin_mcp.core.lifespan")


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    settings = Settings()
    settings.linkedin.profile_id = "owner"
    settings.linkedin.api_enabled = True
    settings.features.messaging_enabled = True
    settings.database.url = f"sqlite+aiosqlite:///{tmp_path}/test.db"
    settings.third_party.rapidapi_key = None
    settings.logging.file = None
    monkeypatch.setattr(inbox, "get_settings", lambda: settings)
    monkeypatch.setattr(lifespan, "get_settings", lambda: settings)
    monkeypatch.setattr(lifespan, "configure_logging", lambda _: None)
    monkeypatch.setattr(lifespan, "logger", Mock())
    monkeypatch.setattr(lifespan, "init_official_client", AsyncMock(return_value=None))
    return settings


def test_foreground_command_distinguishes_preview_new_and_open(isolated, monkeypatch, capsys):
    def invoke(*flags):
        monkeypatch.setattr(sys, "argv", ["inbox", "--posts", "0", "--observations", *flags])
        sample = {
            "browser_previews": [
                {
                    "thread": "Test Buyer",
                    "text": "Can you share an estimate?",
                    "direction": "inbound",
                }
            ]
        }
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(sample)))
        assert inbox.main() == 0
        out, err = capsys.readouterr()
        assert "Test Buyer" not in err and "an estimate" not in err
        return json.loads(out)

    preview = invoke("--preview")
    assert preview["summary"]["by_priority"] == {"high": 1}
    assert preview["recorded"] == 0 and "items" not in preview
    assert not isolated.linkedin.api_enabled and not isolated.features.browser_fallback
    assert invoke("--view", "new")["recorded"] == 1
    assert invoke("--view", "new")["summary"]["returned"] == 0
    assert invoke("--details")["items"][0]["thread"] == "Test Buyer"


@pytest.mark.parametrize(
    "flags",
    [
        ["--watch-minutes", "2", "--observations"],
        ["--watch-minutes", "0"],
        ["--preview", "--watch-minutes", "10"],
        ["--posts", "0", "--comments-only"],
    ],
)
def test_cli_rejects_invalid_polling(monkeypatch, flags):
    monkeypatch.setattr(sys, "argv", ["inbox", *flags])
    with pytest.raises(SystemExit) as exc:
        inbox.main()
    assert exc.value.code == 2


def test_cli_does_not_echo_invalid_observations(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["inbox", "--observations"])
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"unexpected":"private message"}'))
    assert inbox.main() == 1
    out, err = capsys.readouterr()
    assert not out and "private message" not in err


async def test_watch_repeats_with_tracking_and_stops_on_storage_error(
    isolated, monkeypatch, capsys
):
    tool = AsyncMock(
        side_effect=[
            {"success": True, "items": ["private"], "warnings": []},
            {"success": True, "items": ["private"], "warnings": ["no database"]},
        ]
    )
    monkeypatch.setattr(inbox, "scan", tool)
    sleep = AsyncMock()
    monkeypatch.setattr(inbox.asyncio, "sleep", sleep)
    monkeypatch.setattr(sys, "argv", ["inbox", "--comments-only", "--watch-minutes", "5"])
    args = inbox._options()
    assert await inbox.run(args, inbox._arguments(args)) == 1
    sleep.assert_awaited_once_with(300)
    assert tool.await_count == 2
    params = tool.await_args.kwargs
    assert params["record"] and params["view"] == "new" and not params["conversation_limit"]
    assert "private" not in capsys.readouterr().out
    assert not isolated.scheduler.enabled
