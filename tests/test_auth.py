"""Offline authentication checks. No real keychain, browsers or HTTP calls."""

import io
import json
import socket
import ssl
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pydantic import SecretStr

from linkedin_mcp.cli import auth
from linkedin_mcp.config.settings import LoggingSettings
from linkedin_mcp.core import context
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
        "w_member_social",
        "w_member_social_feed",
        "r_member_postAnalytics",
    }


@pytest.mark.parametrize(
    ("flags", "additional"),
    [
        ((), ["w_member_social"]),
        (("--profile-only",), []),
        (("--email",), ["email"]),
        (("--write-posts",), ["w_member_social"]),
        (("--write-comments",), ["w_member_social_feed"]),
        (("--read-posts",), ["r_member_social"]),
        (("--read-comments",), ["r_member_social_feed"]),
        (("--read-analytics",), ["r_member_postAnalytics"]),
        (
            ("--write-comments", "--read-comments", "--write-comments"),
            ["w_member_social_feed", "r_member_social_feed"],
        ),
        (
            ("-c", "--email", "--write-posts"),
            ["w_member_social", "w_member_social_feed", "r_member_postAnalytics", "email"],
        ),
    ],
)
def test_independent_oauth_permissions(monkeypatch, flags, additional):
    def authorize(client, **_options):
        client._access_token = "example"
        client._token_expires_at = int(time.time()) + 864000
        return True

    monkeypatch.setattr(oauth.LinkedInOfficialClient, "authenticate_interactive", authorize)
    assert run_cli(monkeypatch, "oauth", *flags) == 0
    saved = storage.get_official_token()
    assert saved.scopes == ["openid", "profile", *additional]
    # A renewal must not silently switch a read-only grant to the publishing default.
    assert run_cli(monkeypatch, *oauth.renewal_command(saved.scopes).split()[1:]) == 0
    assert set(storage.get_official_token().scopes) == set(saved.scopes)


def test_profile_only_rejects_conflicting_scopes(monkeypatch):
    assert run_cli(monkeypatch, "oauth", "--profile-only", "--write-comments") == 1
    assert storage.get_official_token() is None


def test_read_only_request_does_not_reuse_broader_grant(monkeypatch):
    scopes = ["openid", "profile", "r_member_social_feed", "w_member_social_feed"]
    assert storage.store_official_token(
        storage.TokenData("old", datetime.now(UTC) + timedelta(days=20), scopes)
    )

    def authorize(client, **_options):
        client._access_token = "new"
        client._token_expires_at = int(time.time()) + 864000
        return True

    monkeypatch.setattr(oauth.LinkedInOfficialClient, "authenticate_interactive", authorize)
    assert run_cli(monkeypatch, "oauth", "--read-comments") == 0
    assert storage.get_official_token().scopes == ["openid", "profile", "r_member_social_feed"]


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


@pytest.mark.parametrize(
    "scope",
    [
        "openid,profile r_member_social",
        "openid%20profile+r_member_social",
        "openid%2Cprofile%20r_member_social",
    ],
)
def test_exchange_keeps_granted_scopes_in_memory_and_legacy_files_read_only(tmp_path, scope):
    path = tmp_path / "data" / "oauth_token.json"
    client = oauth.LinkedInOfficialClient("id", "secret")
    response = Mock(status_code=200)
    response.json.return_value = {
        "access_token": "example",
        "expires_in": 3600,
        "scope": scope,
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


@pytest.mark.parametrize("scope", ["", None, {}, ["openid", 12]])
def test_explicit_invalid_grants_never_default_to_requested_scopes(scope):
    client = oauth.LinkedInOfficialClient("id", "secret")
    response = Mock(status_code=200)
    response.json.return_value = {"access_token": "example", "expires_in": 3600, "scope": scope}
    client._session.post = Mock(return_value=response)
    assert not client.exchange_code("code")
    assert not client.is_authenticated


@pytest.fixture
def app_context(monkeypatch):
    settings = auth.get_settings()
    settings.features = SimpleNamespace(messaging_enabled=False)
    settings.linkedin.api_enabled = False
    settings.linkedin.profile_id = None
    ctx = context.AppContext(settings=settings)
    monkeypatch.setattr(context, "get_context", lambda: ctx)
    monkeypatch.setattr(storage, "get_unofficial_cookies", Mock(side_effect=AssertionError))
    return ctx


async def test_mcp_status_reports_loaded_permissions_without_secrets(app_context):
    from linkedin_mcp import server
    from linkedin_mcp.core.lifespan import init_official_client

    scopes = [
        "openid",
        "profile",
        "r_member_social_feed",
        "w_member_social_feed",
        "r_member_postAnalytics",
        "private-metadata",
    ]
    assert storage.store_official_token(
        storage.TokenData("private-token", datetime.now(UTC) + timedelta(days=30), scopes)
    )
    app_context.official_client = await init_official_client(app_context.settings)
    status = await server.get_auth_status()
    assert status["local_only"] and "private" not in json.dumps(status)
    assert status["messaging"]["status"] == status["unofficial_api"]["status"] == "disabled"
    official = status["official_api"]
    assert official["authenticated"] and official["status"] == "loaded_unverified"
    assert set(official["features"]) == {
        "get_my_profile",
        "get_comments_official",
        "get_post_comments",
        "get_comment_replies",
        "create_comment",
        "delete_comment",
        "create_reaction",
        "delete_reaction",
        "get_my_post_analytics",
    }
    permissions = official["permissions"]
    assert permissions["w_member_social_feed"]["flag"] == "--write-comments"
    assert not permissions["w_member_social"]["loaded"]
    assert "publish_draft" in permissions["w_member_social"]["tools"]
    assert "edit_post" in permissions["w_member_social"]["tools"]


async def test_mcp_status_separates_saved_expired_and_replaced_tokens(app_context):
    from linkedin_mcp import server
    from linkedin_mcp.core.lifespan import init_official_client

    assert (await server.get_auth_status())["official_api"]["status"] == "not_configured"
    scopes = ["openid", "profile", "r_member_social_feed"]
    assert storage.store_official_token(
        storage.TokenData("private-token", datetime.now(UTC) - timedelta(days=1), scopes)
    )
    status = await server.get_auth_status()
    assert status["official_api"]["status"] == "expired"
    assert not status["official_api"]["features"]
    assert "--read-comments" in str(status["recommendations"])
    assert "--write-posts" not in str(status["recommendations"])

    expires = datetime.now(UTC) + timedelta(days=2)
    assert storage.store_official_token(storage.TokenData("private-old", expires, scopes))
    assert (await server.get_auth_status())["official_api"]["status"] == "restart_required"
    app_context.official_client = await init_official_client(app_context.settings)
    assert (await server.get_auth_status())["official_api"]["status"] == "expiring_soon"
    assert storage.store_official_token(storage.TokenData("private-new", expires, scopes))
    status = await server.get_auth_status()
    assert status["official_api"]["status"] == "restart_required"
    assert not status["official_api"]["authenticated"]
    assert not status["official_api"]["features"]
    assert "private" not in json.dumps(status)
    assert storage.delete_official_token()
    assert (await server.get_auth_status())["official_api"]["status"] == "restart_required"


async def test_mcp_status_does_not_invent_legacy_grants(app_context, tmp_path):
    from linkedin_mcp import server
    from linkedin_mcp.core.lifespan import init_official_client

    path = tmp_path / "oauth_token.json"
    path.write_text(
        json.dumps({"access_token": "private-legacy", "expires_at": time.time() + 3600})
    )
    app_context.official_client = await init_official_client(app_context.settings)
    status = await server.get_auth_status()
    assert status["official_api"]["status"] == "legacy_file"
    assert not status["official_api"]["features"]
    assert not status["official_api"]["scopes"]
    assert "private" not in json.dumps(status)


async def test_oauth_startup_logs_only_known_scopes_and_safe_renewal_options(monkeypatch):
    from importlib import import_module

    lifecycle = import_module("linkedin_mcp.core.lifespan")
    log = Mock()
    monkeypatch.setattr(lifecycle, "logger", log)
    settings = auth.get_settings()
    scopes = ["openid%20profile%20r_member_social_feed", "private-metadata"]
    assert storage.store_official_token(
        storage.TokenData("private-token", datetime.now(UTC) + timedelta(days=2), scopes)
    )
    client = await lifecycle.init_official_client(settings)
    assert client.scopes == ["openid", "profile", "r_member_social_feed"]
    assert log.warning.call_args.kwargs["recommendation"] == (
        "linkedin-mcp-auth oauth --force --read-comments"
    )
    settings.linkedin.client_secret = Mock()
    settings.linkedin.client_secret.get_secret_value.side_effect = ValueError("private-error")
    assert await lifecycle.init_official_client(settings) is None
    assert "ValueError" in str(log.mock_calls)
    assert "private" not in str(log.mock_calls)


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
    assert callback.tls_context is None
    server.__exit__.assert_called_once()


@pytest.mark.parametrize(
    "url",
    [
        "ftp://localhost:8765/callback",
        "https://example.org:8765/callback",
        "http://0.0.0.0:8765/callback",
        "http://example.org@localhost:8765/callback",
        "http://127.0.0.1:8765/callback?x=1",
        "http://localhost:8765/callback#part",
        "http://localhost/callback",
        "http://localhost:0/callback",
        "http://localhost:65536/callback",
        "http://localhost:invalid/callback",
    ],
)
def test_reject_invalid_callback_before_binding(monkeypatch, url):
    listener = Mock(side_effect=AssertionError)
    monkeypatch.setattr(oauth, "OAuthCallbackServer", listener)
    client = oauth.LinkedInOfficialClient("id", "secret", redirect_uri=url)
    assert not client.authenticate_interactive()
    listener.assert_not_called()
    oauth.webbrowser.open.assert_not_called()


@pytest.mark.parametrize(
    ("scheme", "flags"),
    [
        ("https", []),
        ("https", ["--tls-cert", "private-cert"]),
        ("https", ["--tls-key", "private-key"]),
        ("https", ["--tls-cert", "private-cert", "--tls-key", "private-key"]),
        ("http", ["--tls-cert", "private-cert", "--tls-key", "private-key"]),
    ],
)
def test_invalid_tls_never_falls_back_or_logs_details(monkeypatch, tmp_path, capsys, scheme, flags):
    log = Mock()
    monkeypatch.setattr(oauth, "logger", log)
    monkeypatch.setattr(oauth, "OAuthCallbackServer", Mock(side_effect=AssertionError))
    auth.get_settings().linkedin.redirect_uri = f"{scheme}://127.0.0.1:8765/callback"
    (tmp_path / "private-cert").write_text("private-invalid")
    (tmp_path / "private-key").write_text("private-invalid")
    assert run_cli(monkeypatch, "oauth", *flags) == 1
    oauth.webbrowser.open.assert_not_called()
    assert storage.get_official_token() is None
    assert log.error.called
    assert "private" not in str(log.mock_calls) + str(capsys.readouterr())


def test_https_callback_with_verified_local_tls(monkeypatch, tmp_path, capsys):
    """Exercise the real TLS handshake and callback over an in-process socket pair."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "private-cert.pem"
    key_path = tmp_path / "private-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    redirect = "https://localhost:8765/callback"
    auth.get_settings().linkedin.redirect_uri = redirect
    # Skip the TCP bind. Accept one end of the socket pair as the browser connection.
    server = oauth.OAuthCallbackServer
    monkeypatch.setattr(server, "server_bind", lambda _self: None)
    monkeypatch.setattr(server, "server_activate", lambda _self: None)
    monkeypatch.setattr(server, "handle_request", server._handle_request_noblock)
    response = Mock(status_code=200)
    response.json.return_value = {"access_token": "private-token", "expires_in": 3600}
    exchange = Mock(return_value=response)
    monkeypatch.setattr(oauth.requests.Session, "post", exchange)
    incoming, outgoing = socket.socketpair()
    monkeypatch.setattr(oauth.HTTPServer, "get_request", lambda _self: (incoming, ("127.0.0.1", 1)))

    def visit(url):
        params = parse_qs(urlparse(url).query)
        assert params["redirect_uri"] == [redirect]
        request = f"GET /callback?state={params['state'][0]}&code=private-code HTTP/1.0\r\n\r\n"
        browser = ssl.create_default_context(cafile=cert_path)
        outgoing.settimeout(5)
        with browser.wrap_socket(outgoing, server_hostname="localhost") as conn:
            conn.sendall(request.encode())
            with conn.makefile("rb") as stream:
                return stream.read()

    with incoming, outgoing, ThreadPoolExecutor(max_workers=1) as pool:
        visits = []

        def open_browser(url):
            visits.append(pool.submit(visit, url))
            return True

        monkeypatch.setattr(oauth.webbrowser, "open", open_browser)
        result = run_cli(
            monkeypatch,
            "oauth",
            "--profile-only",
            "--timeout",
            "5",
            "--tls-cert",
            str(cert_path),
            "--tls-key",
            str(key_path),
        )
        reply = visits[0].result()
    assert b"200 OK" in reply and b"private" not in reply
    assert result == 0 and exchange.call_args.kwargs["data"]["code"] == "private-code"
    assert storage.get_official_token().scopes == ["openid", "profile"]
    assert "private" not in str(capsys.readouterr())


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
