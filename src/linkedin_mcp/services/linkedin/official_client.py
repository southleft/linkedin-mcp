"""
LinkedIn Official API Client using OAuth 2.0.

This client uses LinkedIn's official API with proper OAuth authentication,
providing reliable access to user profile data without the challenges
of the unofficial Voyager API.
"""

import json
import secrets
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socket import socket
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import requests
import structlog

logger = structlog.get_logger()


class OAuthCallbackServer(HTTPServer):
    """A one-time callback listener for the local OAuth flow."""

    auth_code: str | None = None
    denied = False
    state: str
    callback_path: str

    def get_request(self) -> tuple[socket, Any]:
        # A browser can preconnect without immediately issuing a GET.
        conn, address = super().get_request()
        conn.settimeout(min(5, self.timeout or 5))
        return conn, address


class OAuthCallbackHandler(BaseHTTPRequestHandler):
    """Do not echo query parameters or log the authorization code."""

    server: OAuthCallbackServer

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler hook
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        if parsed.path != self.server.callback_path:
            self.send_error(404)
            return
        if params.get("state") != [self.server.state]:
            self.send_error(400, "Invalid authorization state")
            return

        if "error" in params:
            self.server.denied = True
            self.send_response(400)
            message = b"Authorization failed. Return to the terminal."
        elif len(params.get("code", [])) == 1:
            self.server.auth_code = params["code"][0]
            self.send_response(200)
            message = b"Authorization received. Return to the terminal to confirm sign-in."
        else:
            self.send_error(400)
            return
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(message)


class LinkedInOfficialClient:
    """
    LinkedIn Official API Client using OAuth 2.0.

    This client provides reliable access to LinkedIn's official API endpoints
    using proper OAuth 2.0 authentication flow.

    Available endpoints with current scopes (openid, profile, email):
    - /v2/userinfo: Get authenticated user's profile (name, email, picture)

    To enable more features, request additional products in the LinkedIn Developer Portal:
    - "Share on LinkedIn": Enables posting content (w_member_social scope)
    - "Advertising API": Marketing and analytics
    """

    # OAuth endpoints
    AUTH_URL = "https://www.linkedin.com/oauth/v2/authorization"
    TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
    API_BASE = "https://api.linkedin.com/v2"

    # Default scopes for Sign In with LinkedIn using OpenID Connect
    DEFAULT_SCOPES = ["openid", "profile", "email"]

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        redirect_uri: str = "http://localhost:8765/callback",
        token_path: Path | None = None,
        scopes: list[str] | None = None,
    ):
        """
        Initialize the LinkedIn Official API client.

        Args:
            client_id: LinkedIn app client ID
            client_secret: LinkedIn app client secret
            redirect_uri: OAuth callback URL (must be registered in LinkedIn Developer Portal)
            token_path: Optional legacy token file to read. New tokens stay in memory.
            scopes: OAuth scopes to request (defaults to openid, profile, email)
        """
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.token_path = token_path
        self.scopes = list(self.DEFAULT_SCOPES if scopes is None else scopes)

        self._access_token: str | None = None
        self._token_expires_at: int | None = None
        self._session = requests.Session()

        # Load existing token if available
        self._load_token()

    def _load_token(self) -> bool:
        """Load token from file if it exists and is valid."""
        if self.token_path is None or not self.token_path.is_file():
            return False

        try:
            with self.token_path.open() as f:
                data = json.load(f)

            expires_at = data.get("expires_at", 0)
            if expires_at > time.time():
                self._access_token = data["access_token"]
                self._token_expires_at = expires_at
                if isinstance(data.get("scopes"), list):
                    self.scopes = data["scopes"]
                logger.info("Loaded existing OAuth token", expires_in=int(expires_at - time.time()))
                return True
            else:
                logger.info("OAuth token expired")
                return False
        except (ValueError, TypeError, AttributeError, KeyError, OSError):
            logger.warning("Failed to load legacy OAuth token")
            return False

    @property
    def is_authenticated(self) -> bool:
        """Check if we have a valid access token."""
        if not self._access_token:
            return False
        return self._token_expires_at is None or self._token_expires_at > time.time()

    def get_authorization_url(self, state: str | None = None, force_consent: bool = False) -> str:
        """
        Generate the OAuth authorization URL.

        Args:
            state: Optional state parameter for CSRF protection
            force_consent: If True, adds prompt=consent to force the consent screen
                          to appear even if user has already authorized the app

        Returns:
            Authorization URL to redirect the user to
        """
        state = state or secrets.token_urlsafe(16)

        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": " ".join(self.scopes),
            "state": state,
        }

        # Add prompt=consent to force the consent screen (OIDC standard parameter)
        # This ensures the user sees the permissions being requested
        if force_consent:
            params["prompt"] = "consent"

        return f"{self.AUTH_URL}?{urlencode(params)}"

    def authenticate_interactive(self, timeout: int = 120, force_consent: bool = False) -> bool:
        """
        Start interactive OAuth flow with local callback server.

        This opens the browser for the user to authenticate and handles
        the callback automatically.

        Args:
            timeout: Maximum seconds to wait for authentication
            force_consent: If True, forces LinkedIn to show the consent screen
                          even if user has already authorized the app

        Returns:
            True if authentication was successful
        """
        parsed = urlparse(self.redirect_uri)
        host = parsed.hostname
        if host not in {"localhost", "127.0.0.1"} or parsed.scheme != "http" or timeout <= 0:
            logger.error("Interactive OAuth needs a loopback callback and positive timeout")
            return False

        try:
            with OAuthCallbackServer((host, parsed.port or 8765), OAuthCallbackHandler) as server:
                server.state = secrets.token_urlsafe(32)
                server.callback_path = parsed.path or "/"
                url = self.get_authorization_url(server.state, force_consent=force_consent)
                if not webbrowser.open(url):
                    logger.error("Unable to open the browser for LinkedIn authentication")
                    return False

                deadline = time.monotonic() + timeout
                while not server.auth_code and not server.denied:
                    server.timeout = deadline - time.monotonic()
                    if server.timeout <= 0:
                        logger.error("OAuth authentication timed out")
                        return False
                    server.handle_request()

                if server.denied:
                    logger.error(
                        "LinkedIn declined authorization. Check your app's approved scopes."
                    )
                    return False
                code = server.auth_code
        except (OSError, ValueError, webbrowser.Error) as exc:
            logger.error("OAuth callback failed", error_type=type(exc).__name__)
            return False

        return code is not None and self.exchange_code(code)

    def exchange_code(self, code: str) -> bool:
        """
        Exchange authorization code for access token.

        Args:
            code: Authorization code from OAuth callback

        Returns:
            True if token exchange was successful
        """
        try:
            response = self._session.post(
                self.TOKEN_URL,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self.redirect_uri,
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=15,
                allow_redirects=False,
            )

            if response.status_code != 200:
                logger.error("Token exchange failed", status=response.status_code)
                return False

            data = response.json()
            access_token = data["access_token"]
            expires_in = int(data.get("expires_in", 5184000))
            if not isinstance(access_token, str) or not access_token or expires_in <= 0:
                return False
            if "scope" in data:
                self.scopes = data["scope"].replace(",", " ").split()

            # Only the CLI persists new tokens, in the system keychain.
            self._access_token = access_token
            self._token_expires_at = int(time.time() + expires_in)
            logger.info("OAuth authentication successful", expires_in=expires_in)
            return True

        except Exception as e:
            logger.error("Token exchange error", error_type=type(e).__name__)
            return False

    def _get_headers(self) -> dict[str, str]:
        """Get headers for API requests."""
        return {
            "Authorization": f"Bearer {self._access_token}",
            "X-RestLi-Protocol-Version": "2.0.0",
            "Content-Type": "application/json",
        }

    def _api_request(
        self,
        method: str,
        endpoint: str,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """
        Make an API request to LinkedIn.

        Args:
            method: HTTP method (GET, POST, etc.)
            endpoint: API endpoint path
            params: Query parameters
            data: Request body data

        Returns:
            Response JSON data or None on error
        """
        if not self.is_authenticated:
            logger.error("Not authenticated - call authenticate_interactive() first")
            return None

        url = f"{self.API_BASE}/{endpoint.lstrip('/')}"

        try:
            response = self._session.request(
                method=method,
                url=url,
                headers=self._get_headers(),
                params=params,
                json=data,
                timeout=15,
            )

            if response.ok:
                payload = response.json() if response.text else {}
                return payload if isinstance(payload, dict) else None
            else:
                logger.error(
                    "API request failed",
                    endpoint=endpoint,
                    status=response.status_code,
                )
                return None

        except Exception as e:
            logger.error("API request error", error_type=type(e).__name__)
            return None

    # ==================== API Methods ====================

    def get_user_info(self) -> dict[str, Any] | None:
        """
        Get the authenticated user's profile information.

        This uses the OpenID Connect userinfo endpoint which provides:
        - sub: User's LinkedIn ID
        - name: Full name
        - given_name: First name
        - family_name: Last name
        - picture: Profile picture URL
        - email: Email address (if email scope is granted)
        - email_verified: Whether email is verified

        Returns:
            User info dict or None on error
        """
        if not self.is_authenticated:
            return None

        try:
            response = self._session.get(
                f"{self.API_BASE}/userinfo",
                headers=self._get_headers(),
                timeout=15,
            )

            if response.ok:
                payload = response.json()
                return payload if isinstance(payload, dict) else None
            else:
                logger.error("Failed to get user info", status=response.status_code)
                return None
        except Exception as e:
            logger.error("Error getting user info", error_type=type(e).__name__)
            return None

    def get_my_profile(self) -> dict[str, Any] | None:
        """
        Get the authenticated user's profile in a format compatible with the MCP tools.

        Returns a normalized profile dict with these fields:
        - id: LinkedIn member ID
        - first_name: First name
        - last_name: Last name
        - name: Full name
        - email: Email address
        - picture_url: Profile picture URL
        - headline: Job title/headline (if available)

        Returns:
            Profile dict or None on error
        """
        user_info = self.get_user_info()
        if not user_info:
            return None

        return {
            "id": user_info.get("sub"),
            "first_name": user_info.get("given_name"),
            "last_name": user_info.get("family_name"),
            "name": user_info.get("name"),
            "email": user_info.get("email"),
            "email_verified": user_info.get("email_verified"),
            "picture_url": user_info.get("picture"),
            "headline": None,  # Not available with OpenID Connect
            "source": "official_api",
        }

    def debug_context(self) -> dict[str, Any]:
        """
        Get debug information about the client state.

        Returns:
            Dict with client status information
        """
        return {
            "client_type": "official",
            "authenticated": self.is_authenticated,
            "token_expires_at": self._token_expires_at,
            "token_valid_for": int(self._token_expires_at - time.time())
            if self._token_expires_at
            else 0,
            "scopes": self.scopes,
            "api_base": self.API_BASE,
            "available_features": [
                "get_user_info",
                "get_my_profile",
            ],
            "unavailable_features": [
                "get_feed (requires Share on LinkedIn product)",
                "search_people (not available in official API)",
                "get_connections (requires additional permissions)",
                "send_message (requires additional permissions)",
                "create_post (requires Share on LinkedIn product)",
            ],
        }
