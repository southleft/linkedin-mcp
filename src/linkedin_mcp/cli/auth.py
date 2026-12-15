"""
LinkedIn MCP Authentication CLI.

Provides commands for:
- Interactive browser sign-in for messaging
- OAuth authentication (official API)
- Cookie extraction (unofficial API)
- Status checking
"""

import argparse
import asyncio
import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from http.cookiejar import CookieJar
from pathlib import Path

from linkedin_mcp.config.settings import get_settings
from linkedin_mcp.core.logging import configure_logging
from linkedin_mcp.services.linkedin.official_client import (
    PROFILE_SCOPES,
    SCOPE_FLAGS,
    LinkedInOfficialClient,
    known_scopes,
    parse_scopes,
    renewal_command,
)
from linkedin_mcp.services.storage.token_storage import (
    CookieData,
    TokenData,
    delete_official_token,
    delete_unofficial_cookies,
    get_official_token,
    get_unofficial_cookies,
    store_official_token,
    store_unofficial_cookies,
)


def _browser_session_path() -> Path:
    from linkedin_mcp.services.linkedin.headless_scraper import HeadlessLinkedInScraper

    return HeadlessLinkedInScraper.DEFAULT_SESSION_DIR / "session.json"


def _legacy_cookie_path() -> Path:
    path = get_settings().session_cookie_path
    if path is None:
        raise ValueError("The local session path was not configured")
    return path


def _legacy_oauth_path() -> Path:
    return _legacy_cookie_path().parent / "oauth_token.json"


async def _sign_in_browser() -> bool:
    from linkedin_mcp.services.linkedin.headless_scraper import HeadlessLinkedInScraper

    scraper = HeadlessLinkedInScraper(interactive=True)
    try:
        authenticated = await scraper.ensure_authenticated()
    finally:
        await scraper.close()
    return authenticated and _browser_session_path().is_file()


def cmd_browser(_args: argparse.Namespace) -> int:
    """Authorize the dedicated LinkedIn messaging session interactively."""
    print("Checking the messaging session. Sign in directly on LinkedIn if prompted.")
    try:
        if asyncio.run(_sign_in_browser()):
            print("LinkedIn browser session saved. Restart any running MCP server.")
            return 0
    except Exception as exc:
        print(f"Browser sign-in failed ({type(exc).__name__}).")
    print("Check that Chromium is installed with 'playwright install chromium' and try again.")
    return 1


def cmd_status(_args: argparse.Namespace) -> int:
    """Check local credential state without connecting to LinkedIn."""
    print("LinkedIn MCP authentication status (local checks only)")
    if _browser_session_path().is_file():
        print("Messaging browser session saved, unverified. Read conversations to verify access.")
    else:
        print("No messaging browser session saved. Run 'linkedin-mcp-auth browser'.")

    official_token = get_official_token(include_expired=True)
    if official_token:
        scopes = known_scopes(official_token.scopes)
        if official_token.is_expired:
            print("OAuth token expired.")
        else:
            print(
                f"OAuth token saved, unverified. Expires in {official_token.days_until_expiry} days."
            )
        if scopes:
            print(f"Stored OAuth scopes include {', '.join(scopes)}.")
        print(f"To renew or review permissions, run '{renewal_command(scopes)}'.")
        if get_settings().linkedin.redirect_uri.lower().startswith("https://"):
            print("For HTTPS sign-in also supply --tls-cert FILE and --tls-key FILE.")
    else:
        print("No OAuth token in the keychain.")
    if _legacy_oauth_path().is_file():
        print(
            "A legacy OAuth file is present. 'linkedin-mcp-auth logout --oauth' clears both stores."
        )

    cookies = get_unofficial_cookies()
    if cookies:
        freshness = "may be stale" if cookies.is_stale else "unverified"
        print(f"Legacy API cookies saved {cookies.hours_since_extraction}h ago, {freshness}.")
    else:
        print("No legacy API cookies in the keychain.")
    return 0


def _requested_scopes(args: argparse.Namespace) -> list[str]:
    scopes = list(PROFILE_SCOPES)
    # Keep the original no-flag publishing flow. Explicit options never imply publishing.
    if not (args.permissions or args.profile_only or args.community_management):
        scopes.append("w_member_social")
    if args.community_management:
        scopes.extend(["w_member_social", "w_member_social_feed", "r_member_postAnalytics"])
    scopes.extend(args.permissions or [])
    return list(dict.fromkeys(scopes))


def cmd_oauth(args: argparse.Namespace) -> int:
    """Start OAuth authentication only for the requested permissions."""
    if args.profile_only and (args.permissions or args.community_management):
        print("Use --profile-only by itself to request just openid and profile.")
        return 1
    settings = get_settings()
    if not settings.linkedin.client_id or not settings.linkedin.client_secret:
        print("Set LINKEDIN_CLIENT_ID and LINKEDIN_CLIENT_SECRET from your LinkedIn developer app.")
        return 1
    if args.timeout <= 0:
        print("Choose an authorization timeout greater than zero.")
        return 1

    scopes = _requested_scopes(args)
    if not args.force:
        existing_token = get_official_token()
        if existing_token and set(scopes) == set(parse_scopes(existing_token.scopes)):
            print("The saved token matches the requested scopes. Use --force to sign in again.")
            return 0

    print(f"Requesting LinkedIn authorization for {', '.join(scopes)}.")
    print("Request all needed permissions together. Changing scopes can invalidate earlier tokens.")
    print("Review the permissions in your browser. Your developer app must have each scope.")

    client = LinkedInOfficialClient(
        client_id=settings.linkedin.client_id.get_secret_value(),
        client_secret=settings.linkedin.client_secret.get_secret_value(),
        redirect_uri=settings.linkedin.redirect_uri,
        scopes=scopes,
    )
    if not client.authenticate_interactive(
        timeout=args.timeout,
        force_consent=args.force,
        tls_cert=args.tls_cert,
        tls_key=args.tls_key,
    ):
        print("Authentication failed or timed out.")
        return 1
    if not client._access_token or not client._token_expires_at:
        print("The OAuth response did not contain a usable token.")
        return 1
    if set(scopes) != set(client.scopes):
        print("Granted permissions differed from the request. No new token was saved.")
        return 1
    token_data = TokenData(
        access_token=client._access_token,
        expires_at=datetime.fromtimestamp(client._token_expires_at, tz=UTC),
        scopes=client.scopes,
    )
    if not store_official_token(token_data):
        print("Could not save the token in your system keychain. Check keychain access and retry.")
        return 1

    print("OAuth token saved in your system keychain. Restart any running MCP server.")
    return 0


def cmd_extract_cookies(args: argparse.Namespace) -> int:
    """Extract cookies from browser."""
    print("\n=== LinkedIn Cookie Extraction ===\n")

    browser = args.browser.lower()

    try:
        import browser_cookie3

        print(f"Extracting cookies from {browser.title()}...")

        # Browser function mapping
        browser_funcs: dict[str, Callable[..., CookieJar]] = {
            "chrome": browser_cookie3.chrome,
            "firefox": browser_cookie3.firefox,
            "edge": browser_cookie3.edge,
            "brave": browser_cookie3.brave,
            "opera": browser_cookie3.opera,
            "opera_gx": browser_cookie3.opera_gx,
            "arc": browser_cookie3.arc,
            "vivaldi": browser_cookie3.vivaldi,
            "chromium": browser_cookie3.chromium,
            "safari": browser_cookie3.safari,
            "librewolf": browser_cookie3.librewolf,
        }

        # Get cookies based on browser
        browser_func = browser_funcs.get(browser)
        if not browser_func:
            print(f"❌ Unsupported browser: {browser}")
            print("   Supported: " + ", ".join(sorted(browser_funcs.keys())))
            return 1

        # Get cookies from multiple LinkedIn domains (JSESSIONID is on .www.linkedin.com)
        li_at = None
        jsessionid = None

        # Try .linkedin.com domain first
        try:
            cookiejar = browser_func(domain_name=".linkedin.com")
            for cookie in cookiejar:
                if cookie.name == "li_at" and not li_at:
                    li_at = cookie.value
                elif cookie.name == "JSESSIONID" and not jsessionid:
                    jsessionid = cookie.value
        except Exception:
            pass

        # Also check .www.linkedin.com specifically (some cookies live there)
        try:
            cookiejar_www = browser_func(domain_name=".www.linkedin.com")
            for cookie in cookiejar_www:
                if cookie.name == "li_at" and not li_at:
                    li_at = cookie.value
                elif cookie.name == "JSESSIONID" and not jsessionid:
                    jsessionid = cookie.value
        except Exception:
            pass

        if not li_at:
            print("❌ Could not find li_at cookie.")
            print()
            print("Make sure you are logged into LinkedIn in your browser:")
            print(f"   1. Open {browser.title()}")
            print("   2. Go to https://www.linkedin.com")
            print("   3. Log in if not already logged in")
            print("   4. Run this command again")
            return 1

        # Store cookies
        cookie_data = CookieData(
            li_at=li_at,
            jsessionid=jsessionid,
            browser=browser,
        )
        if not store_unofficial_cookies(cookie_data):
            print("Could not save cookies. Check system keychain access and retry.")
            return 1

        print()
        print("✅ Cookies extracted successfully!")
        print(f"   Browser: {browser.title()}")
        print("   Cookies stored securely in system keychain")
        print()
        print("Note: These cookies typically last 24-48 hours.")
        print("      Run this command again if you experience auth errors.")

        return 0

    except Exception as e:
        print(f"Cookie extraction failed ({type(e).__name__}).")
        print()
        print("Common issues:")
        print("   - Browser is running (try closing it)")
        print("   - Profile path changed")
        print("   - Permission issues")
        return 1


def cmd_logout(args: argparse.Namespace) -> int:
    """Clear only the requested local credentials, including legacy token files."""
    if not (args.all or args.oauth or args.cookies or args.browser):
        print("Specify --browser, --oauth, --cookies or --all.")
        return 1

    ok = True
    files: list[Path] = []
    if args.all or args.oauth:
        ok = delete_official_token() and ok
        files.append(_legacy_oauth_path())
    if args.all or args.cookies:
        ok = delete_unofficial_cookies() and ok
        cookie_path = _legacy_cookie_path()
        # SESSION_COOKIE_PATH may point outside the app data directory.
        try:
            if cookie_path.is_file() and cookie_path.name != "session_cookies.json":
                cookies = json.loads(cookie_path.read_text())
                if not isinstance(cookies, dict) or not cookies.get("li_at"):
                    raise ValueError("Unrecognized legacy cookie file")
            files.append(cookie_path)
        except (OSError, ValueError):
            print("The configured cookie file was not recognized and was left untouched.")
            ok = False
    if args.all or args.browser:
        files.append(_browser_session_path())
    for path in files:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            ok = False
    if not ok:
        print("Some credentials could not be removed. Check local file and keychain permissions.")
        return 1
    print("Requested local credentials cleared. Restart any running MCP server.")
    return 0


def main() -> int:
    """Main CLI entry point."""
    parser = argparse.ArgumentParser(
        prog="linkedin-mcp-auth",
        description="LinkedIn MCP Authentication CLI",
    )

    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # Status command
    status_parser = subparsers.add_parser("status", help="Check authentication status")
    status_parser.set_defaults(func=cmd_status)

    browser_parser = subparsers.add_parser("browser", help="Sign in to LinkedIn for messaging")
    browser_parser.set_defaults(func=cmd_browser)

    # OAuth command
    oauth_parser = subparsers.add_parser(
        "oauth",
        help="Authenticate via OAuth",
        description=(
            "Request openid and profile plus the permissions you select. Without a permission "
            "flag, the default is --write-posts. Combine all needed flags in one command. "
            "Changing scopes can invalidate previous tokens."
        ),
    )
    oauth_parser.add_argument(
        "--force",
        "-f",
        action="store_true",
        help="Force re-authentication even if already authenticated",
    )
    oauth_parser.add_argument(
        "--timeout",
        "-t",
        type=int,
        default=120,
        help="Timeout in seconds for authentication (default: 120)",
    )
    oauth_parser.add_argument(
        "--tls-cert",
        type=Path,
        metavar="FILE",
        help="Browser-trusted PEM certificate chain for an HTTPS loopback callback",
    )
    oauth_parser.add_argument(
        "--tls-key",
        type=Path,
        metavar="FILE",
        help="Matching unencrypted local PEM key for --tls-cert. HTTPS requires both files.",
    )
    oauth_parser.add_argument(
        "--profile-only",
        action="store_true",
        help="Sign in with openid and profile only",
    )
    oauth_parser.add_argument(
        "--community-management",
        "-c",
        action="store_true",
        help="Shortcut for --write-posts --write-comments --read-analytics",
    )
    for scope, description in (
        ("email", "Request your primary email address"),
        ("w_member_social", "Publish and manage posts using Share on LinkedIn"),
        ("w_member_social_feed", "Write comments, replies and reactions with app approval"),
        ("r_member_social", "Discover posts with restricted member read access"),
        ("r_member_social_feed", "Read comments and replies with restricted member read access"),
        ("r_member_postAnalytics", "Read your post analytics with app approval"),
    ):
        oauth_parser.add_argument(
            SCOPE_FLAGS[scope],
            dest="permissions",
            action="append_const",
            const=scope,
            help=f"{description} ({scope})",
        )
    oauth_parser.set_defaults(func=cmd_oauth)

    # Extract cookies command
    extract_parser = subparsers.add_parser(
        "extract-cookies",
        help="Extract cookies from browser",
    )
    extract_parser.add_argument(
        "--browser",
        "-b",
        default="chrome",
        choices=[
            "chrome",
            "arc",
            "brave",
            "edge",
            "firefox",
            "opera",
            "opera_gx",
            "vivaldi",
            "chromium",
            "safari",
            "librewolf",
        ],
        help="Browser to extract cookies from (default: chrome)",
    )
    extract_parser.set_defaults(func=cmd_extract_cookies)

    # Logout command
    logout_parser = subparsers.add_parser("logout", help="Clear stored credentials")
    logout_parser.add_argument(
        "--all",
        "-a",
        action="store_true",
        help="Clear local browser, OAuth and cookie credentials. Stop the MCP server first.",
    )
    logout_parser.add_argument(
        "--oauth",
        action="store_true",
        help="Clear only OAuth token",
    )
    logout_parser.add_argument(
        "--cookies",
        action="store_true",
        help="Clear only cookies",
    )
    logout_parser.add_argument(
        "--browser",
        action="store_true",
        help="Remove the saved messaging browser session. Stop the MCP server first.",
    )
    logout_parser.set_defaults(func=cmd_logout)

    # Parse arguments
    args = parser.parse_args()

    # Default to status if no command
    if not args.command:
        args = parser.parse_args(["status"])

    # Configure logging - use console format and suppress INFO logs for cleaner CLI output
    settings = get_settings()
    # Override to console format and WARNING level for CLI
    configure_logging(settings.logging.model_copy(update={"level": "WARNING", "format": "console"}))

    # Run command
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
