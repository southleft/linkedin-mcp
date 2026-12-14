"""Offline authentication checks. No real keychain, browsers or HTTP calls."""

import io
import json
import sys
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from pydantic import SecretStr

from linkedin_mcp.cli import auth
from linkedin_mcp.config.settings import LoggingSettings
from linkedin_mcp.services.linkedin import official_client as oauth
from linkedin_mcp.services.linkedin.headless_scraper import HeadlessLinkedInScraper
from linkedin_mcp.services.storage import token_storage as storage


@pytest.fixture(autouse=True)
def isolated_auth(monkeypatch, tmp_path):
    """Isolate local paths, shell settings, credentials and network entry points."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(HeadlessLinkedInScraper, "DEFAULT_SESSION_DIR", tmp_path)
    settings = SimpleNamespace(
        session_cookie_path=tmp_path / "session_cookies.json",
        logging=LoggingSettings.model_construct(),
        linkedin=SimpleNamespace(
            client_id=SecretStr("example-id"),
            client_secret=SecretStr("example-secret"),
            redirect_uri="http://localhost:8765/callback",
        ),
    )
    monkeypatch.setattr(auth, "get_settings", lambda: settings)
    monkeypatch.setattr(auth, "configure_logging", Mock())
    entries = {}
    keyring = SimpleNamespace(
        set_password=lambda _service, key, value: entries.__setitem__(key, value),
        get_password=lambda _service, key: entries.get(key),
        delete_password=lambda _service, key: entries.pop(key, None),
        errors=storage.keyring.errors,
    )
    monkeypatch.setattr(storage, "keyring", keyring)
    monkeypatch.setattr(oauth.requests.Session, "request", Mock(side_effect=AssertionError))
    monkeypatch.setattr(oauth.webbrowser, "open", Mock(side_effect=AssertionError))
    monkeypatch.setattr(
        HeadlessLinkedInScraper, "initialize", AsyncMock(side_effect=AssertionError)
    )


def run_cli(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["linkedin-mcp-auth", *args])
    return auth.main()


def test_status_distinguishes_expired_token_and_saved_session(monkeypatch, tmp_path, capsys):
    token = storage.TokenData("private-value", datetime.now(UTC) - timedelta(days=1), ["profile"])
    assert storage.store_official_token(token)
    assert storage.get_official_token() is None
    assert storage.get_official_token(include_expired=True).is_expired
    assert "private-value" not in repr(token)
    assert run_cli(monkeypatch) == 0
    out = capsys.readouterr().out
    assert "expired" in out and "linkedin-mcp-auth browser" in out
    (tmp_path / "session.json").write_text("private-session")
    assert run_cli(monkeypatch, "status") == 0
    out = capsys.readouterr().out
    assert "Messaging browser session saved, unverified" in out
    assert "private" not in out


@pytest.mark.parametrize("failure", [False, True])
def test_browser_sign_in_closes_even_after_error(monkeypatch, tmp_path, capsys, failure):
    async def sign_in(scraper):
        assert scraper.interactive
        if failure:
            raise RuntimeError("private-error")
        scraper.session_path.write_text("{}")
        return True

    close = AsyncMock()
    monkeypatch.setattr(HeadlessLinkedInScraper, "ensure_authenticated", sign_in)
    monkeypatch.setattr(HeadlessLinkedInScraper, "close", close)
    assert run_cli(monkeypatch, "browser") == int(failure)
    close.assert_awaited_once()
    assert (tmp_path / "session.json").exists() is not failure
    assert "private-error" not in capsys.readouterr().out


def test_oauth_upgrades_insufficient_scopes_without_granting_write(monkeypatch):
    token = storage.TokenData("old", datetime.now() + timedelta(days=30), ["openid", "profile"])
    assert storage.store_official_token(token)
    requested = []

    def authorize(client, **_options):
        requested.append(client.scopes)
        client._access_token = "updated"
        client._token_expires_at = int(time.time()) + 864000
        return True

    monkeypatch.setattr(oauth.LinkedInOfficialClient, "authenticate_interactive", authorize)
    args = ("oauth", "--read-posts", "--read-comments")
    assert run_cli(monkeypatch, *args) == 0
    saved = storage.get_official_token()
    assert saved.access_token == "updated"
    assert set(saved.scopes) == {"openid", "profile", "r_member_social", "r_member_social_feed"}
    assert run_cli(monkeypatch, *args) == 0
    assert len(requested) == 1  # Existing permissions suffice.
    assert run_cli(monkeypatch, "oauth", "--community-management") == 0
    assert set(requested[-1]) == {
        "openid",
        "profile",
        "email",
        "w_member_social",
        "w_member_social_feed",
        "r_member_postAnalytics",
    }


def test_failed_or_incomplete_authorization_does_not_claim_success(monkeypatch, capsys):
    def authorize(client, **_options):
        client._access_token = "private-token"
        client._token_expires_at = int(time.time()) + 86400
        client.scopes = ["openid", "profile", "r_member_social_feed"]
        return True

    monkeypatch.setattr(oauth.LinkedInOfficialClient, "authenticate_interactive", authorize)
    assert run_cli(monkeypatch, "oauth", "--read-posts") == 1
    assert storage.get_official_token() is None
    monkeypatch.setattr(storage.keyring, "set_password", Mock())  # Silent no-op backend
    assert run_cli(monkeypatch, "oauth", "--read-comments") == 1
    out = capsys.readouterr().out
    assert "Could not save" in out and "private-token" not in out


def test_exchange_keeps_granted_scopes_in_memory_and_legacy_files_read_only(tmp_path):
    path = tmp_path / "data" / "oauth_token.json"
    client = oauth.LinkedInOfficialClient("id", "secret")
    response = Mock(status_code=200)
    response.json.return_value = {
        "access_token": "example",
        "expires_in": 3600,
        "scope": "openid,profile r_member_social",
    }
    client._session.post = Mock(return_value=response)
    assert client.exchange_code("code")
    assert client.scopes == ["openid", "profile", "r_member_social"]
    assert client._session.post.call_args.kwargs["timeout"] > 0
    assert not path.exists()

    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {"access_token": "legacy", "expires_at": time.time() + 3600, "scopes": ["profile"]}
        )
    )
    assert not oauth.LinkedInOfficialClient("", "").is_authenticated
    old = oauth.LinkedInOfficialClient("", "", token_path=path)
    assert old.is_authenticated and old.scopes == ["profile"]
    old._session.post = client._session.post
    assert old.exchange_code("new-code")
    assert json.loads(path.read_text())["access_token"] == "legacy"


def test_local_callback_timeout_closes_server(monkeypatch):
    callback = MagicMock(auth_code=None, denied=False)
    server = MagicMock()
    server.__enter__.return_value = callback
    monkeypatch.setattr(oauth, "OAuthCallbackServer", Mock(return_value=server))
    monkeypatch.setattr(oauth.webbrowser, "open", Mock(return_value=True))
    monkeypatch.setattr(oauth, "time", SimpleNamespace(monotonic=Mock(side_effect=[0, 1, 5])))
    client = oauth.LinkedInOfficialClient("id", "secret")
    assert not client.authenticate_interactive(timeout=5)
    callback.handle_request.assert_called_once()
    server.__exit__.assert_called_once()


@pytest.mark.parametrize(
    ("path", "status", "code", "denied"),
    [
        ("/other?state=ok&code=code", 404, None, False),
        ("/callback?code=code&state=wrong", 400, None, False),
        ("/callback?state=ok&error=private-error", 400, None, True),
        ("/callback?state=ok&code=private-code", 200, "private-code", False),
    ],
)
def test_callback_validates_path_and_state_and_never_reflects_values(path, status, code, denied):
    handler = oauth.OAuthCallbackHandler.__new__(oauth.OAuthCallbackHandler)
    handler.server = SimpleNamespace(
        state="ok", callback_path="/callback", auth_code=None, denied=False
    )
    handler.path = path
    handler.send_error = handler.send_response = Mock()
    handler.send_header = handler.end_headers = Mock()
    handler.wfile = io.BytesIO()
    handler.do_GET()
    assert handler.send_response.call_args.args[0] == status
    assert handler.server.auth_code == code and handler.server.denied is denied
    assert b"private" not in handler.wfile.getvalue()


def test_logout_scopes_files_and_keychain_to_requested_credential(monkeypatch, tmp_path):
    assert storage.store_official_token(
        storage.TokenData("token", datetime.now() + timedelta(days=10), ["profile"])
    )
    paths = [
        tmp_path / file
        for file in ("session.json", "oauth_token.json", "session_cookies.json", "unrelated.txt")
    ]
    for path in paths:
        path.write_text("{}")
    assert run_cli(monkeypatch, "logout", "--browser") == 0
    assert not paths[0].exists()
    assert all(path.exists() for path in paths[1:])
    assert storage.get_official_token()
    assert run_cli(monkeypatch, "logout", "--all") == 0
    assert storage.get_official_token() is None
    assert all(not path.exists() for path in paths[:3])
    assert paths[3].exists()


def test_logout_preserves_unrecognized_cookie_override(monkeypatch, tmp_path):
    report = tmp_path / "report.txt"
    report.write_text("unrelated notes")
    auth.get_settings().session_cookie_path = report
    assert run_cli(monkeypatch, "logout", "--cookies") == 1
    assert report.read_text() == "unrelated notes"


def test_failed_keychain_removal_is_reported(monkeypatch):
    token = storage.TokenData("example", datetime.now() + timedelta(days=10), ["profile"])
    assert storage.store_official_token(token)
    monkeypatch.setattr(storage.keyring, "delete_password", Mock())
    assert run_cli(monkeypatch, "logout", "--oauth") == 1
