"""
LinkedIn API client wrapper.

Provides async-compatible wrapper around the tomquirk/linkedin-api library
with session persistence, rate limiting, and retry logic.
"""

import asyncio
import json
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, ParamSpec, TypeVar
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4

from requests.cookies import RequestsCookieJar
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from linkedin_mcp.config.constants import MAX_REQUESTS_PER_HOUR
from linkedin_mcp.core.exceptions import (
    LinkedInAPIError,
    LinkedInAuthError,
    LinkedInRateLimitError,
)
from linkedin_mcp.core.logging import get_logger

logger = get_logger(__name__)

P = ParamSpec("P")
R = TypeVar("R")

_PROFILE_URN = re.compile(r"urn:li:(?:fsd_profile|fs_miniProfile):([\w-]+)")
_CONVERSATION_URN = re.compile(
    r"urn:li:msg_conversation:\((urn:li:fsd_profile:[\w-]+),([\w+/=-]+)\)"
)


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    """LinkedIn uses both plain strings and nullable attributed text."""
    if isinstance(value, dict):
        value = value.get("text")
    return value if isinstance(value, str) else ""


def _timestamp(value: Any) -> int | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,16}", value):
        value = int(value)
    return value if type(value) is int and value > 0 else None


def _profile_urn(*candidates: Any) -> str:
    for candidate in candidates:
        match = _PROFILE_URN.fullmatch(_text(candidate))
        if match:
            return f"urn:li:fsd_profile:{match[1]}"
    return ""


def _thread_url(thread_id: str) -> str:
    return f"https://www.linkedin.com/messaging/thread/{quote(thread_id, safe='=+-_')}/"


def _participant(value: Any, mailbox_urn: str) -> dict[str, Any]:
    participant = _mapping(value)
    member = _mapping(_mapping(participant.get("participantType")).get("member"))
    first = _text(member.get("firstName"))
    last = _text(member.get("lastName"))
    urn = _profile_urn(
        participant.get("hostIdentityUrn"),
        participant.get("profileUrn"),
        member.get("profileUrn"),
        member.get("dashEntityUrn"),
        member.get("entityUrn"),
        participant.get("entityUrn"),
    )
    if not urn:
        # A compound participant URN can include both mailbox and sender.
        # Only use the participant portion if the mailbox matches.
        compound = re.fullmatch(
            r"urn:li:msg_messagingParticipant:\((urn:li:fsd_profile:[\w-]+),"
            r"(urn:li:fsd_profile:[\w-]+)\)",
            _text(participant.get("entityUrn")),
        )
        if compound and compound[1] == mailbox_urn:
            urn = compound[2]
    return {
        "name": f"{first} {last}".strip(),
        "first_name": first,
        "last_name": last,
        "profile_url": _text(member.get("profileUrl")),
        "profile_urn": urn,
        "is_self": urn == mailbox_urn if urn and mailbox_urn else None,
    }


def _messaging_elements(data: dict[str, Any], *keys: str) -> list[dict[str, Any]]:
    """A changed query shape or partial error must never look like a quiet inbox."""
    root = _mapping(data.get("data"))
    if not data.get("errors") and not root.get("errors"):
        for key in keys:
            elements = _mapping(root.get(key)).get("elements")
            if isinstance(elements, list) and all(isinstance(e, dict) and e for e in elements):
                return elements
    raise LinkedInAPIError("LinkedIn returned an incomplete or unsupported messaging response")


class RateLimiter:
    """Token bucket rate limiter for LinkedIn API calls."""

    def __init__(self, max_requests: int = MAX_REQUESTS_PER_HOUR, window_seconds: int = 3600):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.requests: list[datetime] = []
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        """Acquire a rate limit token, waiting if necessary."""
        async with self._lock:
            now = datetime.now()
            cutoff = now - timedelta(seconds=self.window_seconds)

            # Remove expired requests
            self.requests = [r for r in self.requests if r > cutoff]

            if len(self.requests) >= self.max_requests:
                # Calculate wait time
                oldest = min(self.requests)
                wait_time = (oldest + timedelta(seconds=self.window_seconds) - now).total_seconds()

                if wait_time > 0:
                    logger.warning(
                        "Rate limit reached, waiting",
                        wait_seconds=wait_time,
                        request_count=len(self.requests),
                    )
                    raise LinkedInRateLimitError(
                        "Rate limit exceeded",
                        retry_after=int(wait_time),
                    )

            self.requests.append(now)

    @property
    def remaining(self) -> int:
        """Get remaining requests in current window."""
        now = datetime.now()
        cutoff = now - timedelta(seconds=self.window_seconds)
        active = [r for r in self.requests if r > cutoff]
        return max(0, self.max_requests - len(active))


class LinkedInClient:
    """
    Async-compatible LinkedIn API client.

    Wraps the synchronous linkedin-api library with:
    - Async execution via thread pool
    - Session cookie persistence
    - Rate limiting
    - Retry logic with exponential backoff

    Authentication methods (in priority order):
    1. Direct cookies dict (safest, recommended via linkedin-mcp-auth)
    2. Cookie path file (legacy)
    3. Email/password (may cause session issues, not recommended)
    """

    def __init__(
        self,
        email: str | None = None,
        password: str | None = None,
        cookie_path: Path | None = None,
        cookies: dict[str, str] | None = None,
        rate_limit: int = MAX_REQUESTS_PER_HOUR,
        headless_scraper: Any | None = None,
    ):
        """
        Initialize LinkedIn client.

        Args:
            email: LinkedIn email (optional if using cookies)
            password: LinkedIn password (optional if using cookies)
            cookie_path: Path to cookie file (optional)
            cookies: Direct cookies dict with li_at and optionally JSESSIONID
            rate_limit: Max requests per hour
            headless_scraper: Optional HeadlessLinkedInScraper instance for browser-based API calls
        """
        self.email = email
        self.password = password
        self.cookie_path = cookie_path or Path("./data/session_cookies.json")
        self._direct_cookies = cookies  # New: direct cookies from keychain
        self.rate_limiter = RateLimiter(max_requests=rate_limit)
        self._client: Any = None
        self._initialized = False
        self._headless_scraper = headless_scraper
        self._cached_profile_urn: str | None = None
        self.mailbox_public_id: str | None = None
        self._send_lock = asyncio.Lock()

    async def initialize(self) -> None:
        """
        Initialize the LinkedIn client with authentication.

        Authentication priority:
        1. Direct cookies (from keychain, safest)
        2. Cookie file (legacy)
        3. Email/password (may cause session issues)
        """
        if self._initialized:
            logger.info("LinkedIn client already initialized, skipping")
            return

        # Priority 1: Use direct cookies from keychain
        cookies = None
        auth_method = "unknown"

        if self._direct_cookies:
            logger.info(
                "Using direct cookies from keychain",
                has_li_at="li_at" in self._direct_cookies,
                has_jsessionid="JSESSIONID" in self._direct_cookies,
            )
            # Convert dict to RequestsCookieJar
            cookie_jar = RequestsCookieJar()
            for name, value in self._direct_cookies.items():
                if value:  # Only add non-empty cookies
                    cookie_jar.set(name, value, domain=".linkedin.com", path="/")
            cookies = cookie_jar
            auth_method = "keychain_cookies"
        else:
            # Priority 2: Load from cookie file
            logger.info(
                "No direct cookies, checking cookie file",
                cookie_path=str(self.cookie_path),
                cookie_path_exists=self.cookie_path.exists(),
            )
            cookies = await self._load_cookies()
            auth_method = "cookie_file" if cookies else "credentials"

        logger.info(
            "Cookies prepared for initialization",
            has_cookies=cookies is not None,
            cookie_type=type(cookies).__name__ if cookies else None,
            cookie_count=len(cookies) if cookies else 0,
            auth_method=auth_method,
        )

        def create_client() -> Any:
            from linkedin_api import Linkedin

            logger.info(
                "Creating LinkedIn client in executor",
                has_cookies=cookies is not None,
                cookie_count=len(cookies) if cookies else 0,
                auth_method=auth_method,
            )

            # If using cookies only (no password), use empty credentials
            email = self.email or ""
            password = self.password or ""

            # If we have cookies, we might not need credentials
            if cookies and not self.email:
                logger.info(
                    "Using cookie-only authentication (recommended)",
                )

            client = Linkedin(
                email,
                password,
                cookies=cookies,
                refresh_cookies=True,
            )

            logger.info(
                "Linkedin constructor returned",
                client_type=type(client).__name__,
            )

            return client

        try:
            logger.info("Running create_client in executor", auth_method=auth_method)
            self._client = await asyncio.get_event_loop().run_in_executor(
                None, create_client
            )
            self._initialized = True

            logger.info(
                "Client initialized successfully",
                client_type=type(self._client).__name__,
                auth_method=auth_method,
            )

            # Save refreshed cookies (only if using file-based auth)
            if auth_method != "keychain_cookies":
                await self._save_cookies()
                logger.debug("Session cookies saved")

        except Exception as e:
            import traceback
            logger.error(
                "LinkedIn authentication failed",
                error=str(e),
                error_type=type(e).__name__,
                auth_method=auth_method,
                traceback=traceback.format_exc(),
            )
            raise LinkedInAuthError(
                "Failed to authenticate with LinkedIn",
                cause=e,
            ) from e

    async def _load_cookies(self) -> RequestsCookieJar | None:
        """Load session cookies from file and convert to RequestsCookieJar."""
        logger.info("Checking for cookies", path=str(self.cookie_path), exists=self.cookie_path.exists())

        if not self.cookie_path.exists():
            logger.warning("Cookie file not found", path=str(self.cookie_path))
            return None

        try:
            content = await asyncio.get_event_loop().run_in_executor(
                None, lambda: self.cookie_path.read_text()
            )
            cookie_dict = json.loads(content)
            cookie_keys = list(cookie_dict.keys()) if cookie_dict else []
            logger.info("Loaded session cookies", keys=cookie_keys, count=len(cookie_dict))

            # Convert dict to RequestsCookieJar (required by linkedin-api)
            cookie_jar = RequestsCookieJar()
            for name, value in cookie_dict.items():
                cookie_jar.set(name, value, domain=".linkedin.com", path="/")

            logger.info("Converted cookies to RequestsCookieJar")
            return cookie_jar
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("Failed to load cookies", error=str(e))
            return None

    async def _save_cookies(self) -> None:
        """Save session cookies to file, preserving existing browser cookies.

        This method merges refreshed cookies with existing ones to preserve
        browser-set cookies (bcookie, lidc, bscookie, etc.) that are required
        for full API access.
        """
        if not self._client or self._direct_cookies:
            return

        try:
            self.cookie_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

            if hasattr(self._client, "client") and hasattr(self._client.client, "cookies"):
                new_cookies = dict(self._client.client.cookies)

                # Load existing cookies to preserve browser-set cookies
                existing_cookies = {}
                if self.cookie_path.exists():
                    try:
                        content = await asyncio.get_event_loop().run_in_executor(
                            None, lambda: self.cookie_path.read_text()
                        )
                        existing_cookies = json.loads(content)
                    except (json.JSONDecodeError, OSError):
                        pass

                # Merge: existing cookies as base, update with new/refreshed cookies
                merged_cookies = {**existing_cookies, **new_cookies}

                # Only save if we have cookies to save
                if merged_cookies:

                    def write_cookies() -> None:
                        # The temporary file is owner-only, including on first write.
                        with NamedTemporaryFile(
                            mode="w", dir=self.cookie_path.parent, delete=False
                        ) as temp:
                            path = Path(temp.name)
                            try:
                                json.dump(merged_cookies, temp)
                                temp.close()
                                path.replace(self.cookie_path)
                            finally:
                                path.unlink(missing_ok=True)

                    await asyncio.get_event_loop().run_in_executor(None, write_cookies)
                    logger.debug(
                        "Session cookies saved",
                        existing_count=len(existing_cookies),
                        new_count=len(new_cookies),
                        merged_count=len(merged_cookies),
                    )

        except Exception as e:
            logger.warning("Failed to save cookies", error=str(e))

    def _ensure_initialized(self) -> None:
        """Ensure client is initialized."""
        if not self._initialized or not self._client:
            raise LinkedInAuthError("LinkedIn client not initialized")

    async def _get_headless_scraper(self) -> Any:
        """Get or create a HeadlessLinkedInScraper for browser-based API calls.

        Run linkedin-mcp-auth browser to create or renew the saved session.
        MCP calls never launch an interactive sign-in window.

        Returns:
            Authenticated HeadlessLinkedInScraper instance.

        Raises:
            LinkedInAPIError: If playwright is not installed.
        """
        if self._headless_scraper is not None:
            return self._headless_scraper

        try:
            from linkedin_mcp.services.linkedin.headless_scraper import (
                HeadlessLinkedInScraper,
            )
        except ImportError as e:
            raise LinkedInAPIError(
                "Browser automation required for messaging API but playwright is not installed. "
                "Install with: pip install playwright && playwright install chromium",
                cause=e,
            ) from e

        # Persistent session directory — survives MCP server restarts
        scraper = HeadlessLinkedInScraper()
        # Authentication is handled lazily by ensure_authenticated() on first api_fetch()

        self._headless_scraper = scraper
        return scraper

    async def _execute(self, method: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
        """Execute a sync API method asynchronously with rate limiting."""
        self._ensure_initialized()
        await self.rate_limiter.acquire()

        try:
            result = await asyncio.get_event_loop().run_in_executor(
                None, lambda: method(*args, **kwargs)
            )
            return result
        except Exception as e:
            error_str = str(e).lower()

            if "rate" in error_str or "limit" in error_str or "429" in error_str:
                raise LinkedInRateLimitError(str(e), cause=e) from e
            elif "auth" in error_str or "login" in error_str or "401" in error_str:
                raise LinkedInAuthError(str(e), cause=e) from e
            else:
                raise LinkedInAPIError(str(e), cause=e) from e

    # ==========================================================================
    # Profile Methods
    # ==========================================================================

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type(LinkedInAPIError),
    )
    async def get_profile(self, public_id: str) -> dict[str, Any]:
        """
        Get a LinkedIn profile by public ID.

        Args:
            public_id: LinkedIn public ID (e.g., "johndoe")

        Returns:
            Profile data dictionary
        """
        logger.info("Fetching profile", public_id=public_id)
        return await self._execute(self._client.get_profile, public_id)

    async def get_own_profile(self) -> dict[str, Any]:
        """Get the authenticated user's profile."""
        logger.info("Fetching own profile")
        return await self._execute(self._client.get_user_profile)

    async def get_profile_connections(self, limit: int = 50) -> list[dict[str, Any]]:
        """Get user's connections.

        First fetches the authenticated user's profile to get their URN,
        then retrieves their connections.
        """
        logger.info("Fetching connections", limit=limit)

        # First get the user's own profile to extract their URN
        own_profile = await self._execute(self._client.get_user_profile)

        # Extract URN from profile - it can be in different fields
        urn_id = None
        if own_profile:
            # First check miniProfile (where LinkedIn usually puts the data)
            mini_profile = own_profile.get("miniProfile", {})

            # Try different possible URN locations
            urn_id = (
                own_profile.get("member_urn")
                or own_profile.get("entityUrn")
                or own_profile.get("urn_id")
                or mini_profile.get("entityUrn")
                or mini_profile.get("objectUrn")
            )

            # If URN is in format "urn:li:member:123456" or "urn:li:fs_miniProfile:...", extract just the ID
            if urn_id and ":" in str(urn_id):
                urn_id = str(urn_id).split(":")[-1]

            # Also try public_id if URN not found
            if not urn_id:
                urn_id = (
                    own_profile.get("public_id")
                    or own_profile.get("publicIdentifier")
                    or mini_profile.get("publicIdentifier")
                )

        if not urn_id:
            logger.error("Could not extract URN from own profile", profile_keys=list(own_profile.keys()) if own_profile else [])
            raise LinkedInAPIError("Could not determine user URN for fetching connections")

        logger.info("Got user URN for connections", urn_id=urn_id)
        return await self._execute(self._client.get_profile_connections, urn_id=urn_id)

    # ==========================================================================
    # Feed & Posts Methods
    # ==========================================================================

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type(LinkedInAPIError),
    )
    async def get_feed(self, limit: int = 10) -> list[dict[str, Any]]:
        """
        Get the user's LinkedIn feed.

        Tries the linkedin-api library first, then falls back to headless browser.

        Args:
            limit: Maximum number of posts to return

        Returns:
            List of feed posts
        """
        logger.info("Fetching feed", limit=limit)
        try:
            return await self._execute(self._client.get_feed_posts, limit=limit)
        except Exception as e:
            logger.warning("linkedin-api get_feed failed, falling back to headless browser", error=str(e))
            return await self.get_feed_posts_headless(limit=limit)

    async def get_profile_posts(
        self,
        public_id: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Get posts from a specific profile."""
        logger.info("Fetching profile posts", public_id=public_id, limit=limit)
        return await self._execute(
            self._client.get_profile_posts,
            public_id,
            post_count=limit,
        )

    async def create_post(
        self,
        text: str,
        visibility: str = "PUBLIC",
    ) -> dict[str, Any]:
        """
        Create a new LinkedIn post.

        Args:
            text: Post content
            visibility: Post visibility (PUBLIC, CONNECTIONS, LOGGED_IN)

        Returns:
            Created post data
        """
        logger.info("Creating post", visibility=visibility, length=len(text))
        return await self._execute(self._client.post, text)

    # ==========================================================================
    # Engagement Methods
    # ==========================================================================

    async def get_post_reactions(self, post_urn: str) -> list[dict[str, Any]]:
        """Get reactions on a post."""
        logger.info("Fetching post reactions", post_urn=post_urn)
        return await self._execute(self._client.get_post_reactions, post_urn)

    async def get_post_comments(
        self,
        post_urn: str,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """The legacy library prepends activity: itself and rejects other post IDs."""
        activity_id = post_urn.removeprefix("urn:li:activity:")
        if not re.fullmatch(r"[0-9]+", activity_id) or limit < 1:
            raise ValueError("Expected an activity URN or numeric activity ID and a positive limit")
        logger.info("Fetching post comments", post_urn=post_urn, limit=limit)
        comments = await self._execute(
            self._client.get_post_comments, activity_id, comment_count=limit
        )
        # linkedin-api reports failed requests as [{}] and can over-fetch on later pages.
        if not isinstance(comments, list) or any(not _mapping(comment) for comment in comments):
            raise LinkedInAPIError("LinkedIn returned an invalid comments page")
        return comments[:limit]

    async def react_to_post(
        self,
        post_urn: str,
        reaction_type: str = "LIKE",
    ) -> None:
        """React to a post."""
        logger.info("Reacting to post", post_urn=post_urn, reaction=reaction_type)
        await self._execute(self._client.react_to_post, post_urn, reaction_type)

    async def comment_on_post(self, post_urn: str, text: str) -> dict[str, Any]:
        """Add a comment to a post."""
        logger.info("Commenting on post", post_urn=post_urn)
        return await self._execute(self._client.comment_on_post, post_urn, text)

    async def reply_to_comment(
        self,
        comment_urn: str,
        text: str,
    ) -> dict[str, Any]:
        """Reply to a comment."""
        logger.info("Replying to comment", comment_urn=comment_urn)
        # LinkedIn API uses post_comment on the comment URN for replies
        return await self._execute(self._client.comment_on_post, comment_urn, text)

    async def unreact_to_post(self, post_urn: str) -> None:
        """Remove reaction from a post."""
        logger.info("Removing reaction from post", post_urn=post_urn)
        await self._execute(self._client.unpost_react, post_urn)

    # ==========================================================================
    # Connection Methods
    # ==========================================================================

    async def send_connection_request(
        self,
        public_id: str,
        message: str | None = None,
    ) -> dict[str, Any]:
        """
        Send a connection request to a profile.

        Args:
            public_id: LinkedIn public ID
            message: Optional personalized message

        Returns:
            dict with success status and details
        """
        logger.info("Sending connection request", public_id=public_id)
        result = await self._execute(
            self._client.add_connection,
            public_id,
            message=message,
        )

        # linkedin-api add_connection returns True on ERROR, False on success
        if result is True:
            return {
                "success": False,
                "error": "LinkedIn API returned an error. Connection request may not have been sent.",
            }

        return {
            "success": True,
            "message": "Connection request sent successfully",
            "profile_id": public_id,
        }

    async def remove_connection(self, public_id: str) -> dict[str, Any]:
        """Remove a connection.

        Returns:
            dict with success status and details
        """
        logger.info("Removing connection", public_id=public_id)
        result = await self._execute(self._client.remove_connection, public_id)

        # linkedin-api remove_connection returns True on ERROR, False on success
        if result is True:
            return {
                "success": False,
                "error": "LinkedIn API returned an error. Connection may not have been removed.",
            }

        return {
            "success": True,
            "message": "Connection removed successfully",
            "profile_id": public_id,
        }

    async def get_pending_invitations(
        self,
        start: int = 0,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """
        Get pending connection invitations (received).

        Note: The LinkedIn API only supports fetching received invitations.
        Sent invitations are not available through this endpoint.

        Args:
            start: Offset for pagination
            limit: Maximum invitations to return

        Returns:
            List of pending invitations
        """
        logger.info("Fetching invitations", start=start, limit=limit)
        return await self._execute(self._client.get_invitations, start=start, limit=limit)

    async def accept_invitation(self, invitation_id: str, shared_secret: str) -> dict[str, Any]:
        """Accept a connection invitation.

        Returns:
            dict with success status and details
        """
        logger.info("Accepting invitation", invitation_id=invitation_id)
        result = await self._execute(
            self._client.reply_invitation,
            invitation_id,
            shared_secret,
            action="accept",
        )

        # linkedin-api reply_invitation returns True on ERROR, False on success
        if result is True:
            return {
                "success": False,
                "error": "LinkedIn API returned an error. Invitation may not have been accepted.",
            }

        return {
            "success": True,
            "message": "Connection invitation accepted successfully",
            "invitation_id": invitation_id,
        }

    async def reject_invitation(self, invitation_id: str, shared_secret: str) -> dict[str, Any]:
        """Reject a connection invitation.

        Returns:
            dict with success status and details
        """
        logger.info("Rejecting invitation", invitation_id=invitation_id)
        result = await self._execute(
            self._client.reply_invitation,
            invitation_id,
            shared_secret,
            action="ignore",
        )

        # linkedin-api reply_invitation returns True on ERROR, False on success
        if result is True:
            return {
                "success": False,
                "error": "LinkedIn API returned an error. Invitation may not have been rejected.",
            }

        return {
            "success": True,
            "message": "Connection invitation rejected successfully",
            "invitation_id": invitation_id,
        }

    # ==========================================================================
    # Messaging Methods (GraphQL-based - LinkedIn migrated from legacy REST)
    # ==========================================================================

    async def get_mailbox_urn(self) -> str:
        """Identify the browser account. The legacy client may use a different login."""
        if self._cached_profile_urn:
            return self._cached_profile_urn

        self.mailbox_public_id = None
        me = await self._headless_api_fetch("https://www.linkedin.com/voyager/api/me")
        data = _mapping(me.get("data"))
        mini = _mapping(me.get("miniProfile") or data.get("miniProfile"))
        reference = _profile_urn(me.get("*miniProfile"), data.get("*miniProfile"))
        included = [item for item in me.get("included") or [] if isinstance(item, dict)]
        urn = _profile_urn(
            reference,
            mini.get("dashEntityUrn"),
            mini.get("entityUrn"),
            me.get("entityUrn"),
            data.get("entityUrn"),
        )
        if not urn:
            # Normalized /me responses sometimes return only one included profile.
            profiles = {
                _profile_urn(item.get("dashEntityUrn"), item.get("entityUrn")) for item in included
            }
            profiles.discard("")
            if len(profiles) != 1:
                raise LinkedInAuthError("Could not verify mailbox. Run linkedin-mcp-auth browser")
            urn = profiles.pop()

        # Do not use a slug from another included profile or a separate cookie login.
        profiles_to_check = [mini, *included] if reference else [mini]
        slugs = {
            _text(profile.get("publicIdentifier"))
            for profile in profiles_to_check
            if _profile_urn(profile.get("dashEntityUrn"), profile.get("entityUrn")) == urn
        }
        slugs.discard("")
        if len(slugs) == 1:
            slug = slugs.pop()
            if re.fullmatch(r"[\w-]+", slug):
                self.mailbox_public_id = slug

        self._cached_profile_urn = urn
        return urn

    @staticmethod
    def _build_graphql_url(query_id: str, variables: str) -> str:
        """Build a GraphQL URL with LinkedIn's REST-like variable encoding.

        LinkedIn expects: variables=(key:urn%3Ali%3Afsd_profile%3AXXX)
        Top-level commas between key:value pairs stay literal,
        but values are fully percent-encoded.

        Args:
            query_id: The GraphQL query ID.
            variables: Pre-formatted LinkedIn-style variable string.

        Returns:
            Fully constructed URL string.
        """

        def _split_top_level(s: str) -> list[str]:
            """Split on commas not inside parentheses."""
            parts: list[str] = []
            depth = 0
            current: list[str] = []
            for ch in s:
                if ch == "(":
                    depth += 1
                    current.append(ch)
                elif ch == ")":
                    depth -= 1
                    current.append(ch)
                elif ch == "," and depth == 0:
                    parts.append("".join(current))
                    current = []
                else:
                    current.append(ch)
            if current:
                parts.append("".join(current))
            return parts

        encoded_parts = []
        for pair in _split_top_level(variables):
            key, _, value = pair.partition(":")
            if value:
                encoded_parts.append(f"{key.strip()}:{quote(value.strip(), safe='')}")
            else:
                encoded_parts.append(key.strip())
        encoded_vars = ",".join(encoded_parts)
        return (
            f"https://www.linkedin.com/voyager/api/voyagerMessagingGraphQL/graphql"
            f"?queryId={query_id}&variables=({encoded_vars})"
        )

    async def _graphql_fetch_async(self, query_id: str, variables: str) -> dict[str, Any]:
        """Read messaging data in the dedicated signed-in browser.

        Args:
            query_id: The GraphQL query ID (e.g., 'messengerConversations.0d5e6781bbee71c3e51c8843c6519f48')
            variables: Pre-formatted LinkedIn-style variable string.

        Returns:
            Parsed JSON response dict.

        Raises:
            LinkedInAPIError: On HTTP errors or invalid responses.
            LinkedInAuthError: On authentication failures.
            LinkedInRateLimitError: On rate limiting.
        """
        result = await self._headless_api_fetch(
            self._build_graphql_url(query_id, variables),
            headers={"Accept": "application/graphql"},
        )
        if not _mapping(result.get("data")) or result.get("errors"):
            raise LinkedInAPIError("LinkedIn did not return a complete messaging response")
        return result

    @staticmethod
    def _normalize_conversation(element: dict[str, Any], mailbox_urn: str = "") -> dict[str, Any]:
        """Normalize a conversation, keeping the newest embedded message and its author."""
        participants = [
            _participant(p, mailbox_urn) for p in element.get("conversationParticipants") or []
        ]
        title = _text(element.get("title")) or ", ".join(
            p["name"] for p in participants if p["name"] and not p["is_self"]
        )
        embedded = _mapping(element.get("messages")).get("elements") or []
        latest = max(
            (m for m in embedded if isinstance(m, dict) and m),
            key=lambda m: _timestamp(m.get("deliveredAt")) or 0,
            default=None,
        )
        message = LinkedInClient._normalize_message(latest, mailbox_urn) if latest else None
        preview = (message and message["body"]) or _text(element.get("descriptionText"))
        unread = element.get("unreadCount")
        unread = unread if type(unread) is int and unread >= 0 else 0
        conversation_id = _text(element.get("entityUrn"))
        thread = _CONVERSATION_URN.fullmatch(conversation_id)
        return {
            "conversation_id": conversation_id,
            "thread_url": _thread_url(thread[2]) if thread else None,
            "backend_urn": _text(element.get("backendUrn")),
            "mailbox_urn": mailbox_urn,
            "title": title,
            "last_message_preview": preview,
            "last_message": message,
            "last_message_direction": message["direction"] if message else "unknown",
            "participants": participants,
            "last_activity_at": _timestamp(element.get("lastActivityAt"))
            or (message and message["delivered_at"]),
            "created_at": _timestamp(element.get("createdAt")),
            "unread_count": unread,
            "is_read": not unread and element.get("read") is not False,
            "is_group_chat": True if len(participants) > 2 else element.get("groupChat"),
            "state": _text(element.get("state")),
            "notification_status": _text(element.get("notificationStatus")),
            "categories": element.get("categories") or [],
        }

    @staticmethod
    def _normalize_message(element: dict[str, Any], mailbox_urn: str = "") -> dict[str, Any]:
        """Use stable LinkedIn identities for direction, never names or unread flags."""
        sender = _participant(element.get("sender"), mailbox_urn)
        is_self = sender["is_self"]
        direction = "unknown" if is_self is None else ("outbound" if is_self else "inbound")
        return {
            "message_id": _text(
                element.get("entityUrn")
                or element.get("backendUrn")
                or element.get("backendMessageUrn")
            ),
            "conversation_urn": _text(element.get("backendConversationUrn")),
            "sender_name": sender["name"],
            "sender_first_name": sender["first_name"],
            "sender_last_name": sender["last_name"],
            "sender_profile_urn": sender["profile_urn"],
            "sender_profile_url": sender["profile_url"],
            "is_from_me": is_self,
            "direction": direction,
            "body": _text(element.get("body")),
            "delivered_at": _timestamp(element.get("deliveredAt")),
        }

    async def get_conversations(self, limit: int = 20) -> list[dict[str, Any]]:
        """Get messaging conversations via LinkedIn's GraphQL messaging API.

        Args:
            limit: Maximum number of conversations to return (default: 20).

        Returns:
            List of normalized conversation dicts with participants, previews, and metadata.
        """
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        logger.info("Fetching conversations via GraphQL", limit=limit)

        mailbox_urn = await self.get_mailbox_urn()
        variables = f"mailboxUrn:{mailbox_urn}"

        data = await self._graphql_fetch_async(
            query_id="messengerConversations.0d5e6781bbee71c3e51c8843c6519f48",
            variables=variables,
        )

        elements = _messaging_elements(data, "messengerConversationsBySyncToken")
        conversations = [self._normalize_conversation(el, mailbox_urn) for el in elements[:limit]]
        if any(not conv["conversation_id"] for conv in conversations):
            raise LinkedInAPIError("Conversation response is missing a thread identifier")
        for conversation in conversations:
            thread = _CONVERSATION_URN.fullmatch(conversation["conversation_id"])
            if thread and thread[1] != mailbox_urn:
                self._cached_profile_urn = self.mailbox_public_id = None
                raise LinkedInAuthError("Unexpected mailbox. Run linkedin-mcp-auth browser")

        logger.info("Fetched conversations via GraphQL", count=len(conversations))
        return conversations

    async def get_conversation(
        self,
        conversation_id: str,
        before_timestamp: int | None = None,
        count: int = 20,
    ) -> dict[str, Any]:
        """Get messages for a specific conversation via LinkedIn's GraphQL messaging API.

        Args:
            conversation_id: Conversation URN (e.g., 'urn:li:msg_conversation:(urn:li:fsd_profile:XXX,YYY)')
            before_timestamp: Load messages delivered before this timestamp (for pagination).
            count: Number of messages to fetch (default: 20).

        Returns:
            Dict with conversation_id, messages list, and pagination info.
        """
        if not 1 <= count <= 100:
            raise ValueError("count must be between 1 and 100")
        if before_timestamp is not None and before_timestamp <= 0:
            raise ValueError("before_timestamp must be a positive timestamp in milliseconds")
        thread = _CONVERSATION_URN.fullmatch(conversation_id)
        if not thread:
            raise ValueError("Use a conversation URN from get_conversations")
        mailbox_urn = await self.get_mailbox_urn()
        if thread[1] != mailbox_urn:
            raise ValueError("Conversation belongs to a different mailbox")

        if before_timestamp is not None:
            # Paginated query with deliveredAt cursor
            variables = (
                f"deliveredAt:{before_timestamp},"
                f"conversationUrn:{conversation_id},"
                f"countBefore:{count},countAfter:0"
            )
            query_id = "messengerMessages.d8ea76885a52fd5dc5c317078ab7c977"
        else:
            # Initial load
            variables = f"conversationUrn:{conversation_id}"
            query_id = "messengerMessages.5846eeb71c981f11e0134cb6626cc314"

        data = await self._graphql_fetch_async(
            query_id=query_id,
            variables=variables,
        )

        elements = _messaging_elements(
            data,
            "messengerMessagesBySyncToken",
            "messengerMessagesByConversation",
            "messengerMessagesByAnchorTimestamp",
        )
        messages = [self._normalize_message(el, mailbox_urn) for el in elements]
        if any(not (m["message_id"] or m["delivered_at"]) for m in messages):
            raise LinkedInAPIError("Missing message identifiers and timestamps")
        if before_timestamp is not None:
            if any(m["delivered_at"] is None for m in messages):
                raise LinkedInAPIError("Cannot page messages without a timestamp")
            # Some responses repeat the cursor message. Never return a stalled cursor.
            messages = [m for m in messages if m["delivered_at"] < before_timestamp]
        messages.sort(key=lambda m: m["delivered_at"] or 0, reverse=True)
        split_timestamp = (
            len(messages) > count
            and messages[count - 1]["delivered_at"] == messages[count]["delivered_at"]
        )
        messages = messages[:count]
        oldest = min((m["delivered_at"] for m in messages if m["delivered_at"]), default=None)
        return {
            "conversation_id": conversation_id,
            "thread_url": _thread_url(thread[2]),
            "mailbox_urn": mailbox_urn,
            "messages": messages,
            "message_count": len(messages),
            "oldest_timestamp": oldest,
            # The initial sync query has a server-defined page size independent of count.
            "has_more": oldest is not None and (before_timestamp is None or len(elements) >= count),
            "pagination_warning": (
                "Messages share a timestamp at the page boundary. Increase count before paging."
                if split_timestamp
                else None
            ),
        }

    async def search_conversations(self, query: str, limit: int = 50) -> list[dict[str, Any]]:
        """Search conversations by participant name or message content.

        Fetches conversations and filters locally by matching the query string
        against participant names and last message previews.

        Args:
            query: Search string to match against participant names or message previews.
            limit: Maximum conversations to fetch before filtering (default: 50).

        Returns:
            List of normalized conversation dicts that match the query.
        """
        logger.info("Searching conversations", limit=limit)
        query_lower = query.lower()

        all_conversations = await self.get_conversations(limit=limit)

        matches = []
        for conv in all_conversations:
            # Check participant names
            for p in conv.get("participants", []):
                if query_lower in p.get("name", "").lower():
                    matches.append(conv)
                    break
            else:
                # Check title and message preview
                title = conv.get("title", "").lower()
                preview = conv.get("last_message_preview", "").lower()
                if query_lower in title or query_lower in preview:
                    matches.append(conv)

        logger.info("Search conversations matched", matches=len(matches))
        return matches

    async def send_message(self, recipients: list[str], text: str) -> dict[str, Any]:
        """Use one verified send path. Never retry a failed send via another transport."""
        return await self.send_message_headless(recipients=recipients, text=text)

    @staticmethod
    def _image_upload(path: str) -> dict[str, Any]:
        """Pass only validated image bytes to the browser, never an arbitrary file path."""
        image = Path(path)
        if not image.is_absolute() or not image.is_file() or image.is_symlink():
            raise ValueError("Provide an absolute path to a regular image file")
        max_bytes = 10 * 1024 * 1024
        with image.open("rb") as source:
            content = source.read(max_bytes + 1)
        if len(content) > max_bytes:
            raise ValueError("Image exceeds 10 MB")
        formats = {
            ".png": ("image/png", b"\x89PNG\r\n\x1a\n"),
            ".jpg": ("image/jpeg", b"\xff\xd8\xff"),
            ".jpeg": ("image/jpeg", b"\xff\xd8\xff"),
            ".gif": ("image/gif", b"GIF8"),
        }
        suffix = image.suffix.lower()
        if suffix not in formats or not content.startswith(formats[suffix][1]):
            raise ValueError("Only PNG, JPEG and GIF images with matching extensions are supported")
        return {"name": image.name, "mimeType": formats[suffix][0], "buffer": content}

    @staticmethod
    async def _send_image(
        page: Any, thread_url: str, text: str, image: dict[str, Any]
    ) -> dict[str, Any]:
        """Use only the unique empty composer at the requested thread, with a loaded preview."""
        form = page.locator("main form.msg-form:visible")
        await form.first.wait_for(state="visible", timeout=10000)
        editor = form.locator(".msg-form__contenteditable:visible")
        attachment = form.locator('input[accept="image/*"].msg-form__attachment-upload-input')
        preview = form.locator(".msg-form__attachment, .msg-form__attachment-preview")
        button = form.locator(".msg-form__send-button:visible")
        if (
            page.url != thread_url
            or await form.count() != 1
            or await editor.count() != 1
            or await attachment.count() != 1
            or await button.count() != 1
            or (await editor.inner_text()).strip()
            or await preview.count()
        ):
            return {"success": False, "error": "Could not verify a single empty thread composer"}

        await attachment.set_input_files(image)
        await preview.first.wait_for(state="visible", timeout=15000)
        await editor.fill(text)
        if (
            page.url != thread_url
            or (await editor.inner_text()).strip() != text.strip()
            or not await preview.first.is_visible()
            or not await button.is_enabled()
        ):
            return {"success": False, "error": "Could not verify the thread, message and image"}

        async with page.expect_response(
            lambda response: response.request.method == "POST"
            and "voyagerMessagingDashMessengerMessages?action=createMessage" in response.url,
            timeout=15000,
        ) as pending:
            await button.click(timeout=5000)
        response = await pending.value
        if not response.ok:
            raise LinkedInAPIError("Image message was not confirmed")
        return _mapping(await response.json())

    async def send_message_headless(
        self,
        text: str,
        conversation_id: str | None = None,
        recipients: list[str] | None = None,
        image_path: str | None = None,
    ) -> dict[str, Any]:
        """Reply once to a supplied thread or a uniquely verified direct conversation."""
        if not text or not text.strip():
            return {"success": False, "error": "Message text cannot be empty"}
        if bool(conversation_id) == bool(recipients):
            return {"success": False, "error": "Provide either conversation_id or recipients"}
        if recipients and (len(recipients) != 1 or not recipients[0].strip()):
            return {"success": False, "error": "Provide exactly one recipient or a conversation ID"}

        image = None
        if image_path:
            try:
                image = await asyncio.to_thread(self._image_upload, image_path)
            except (ValueError, OSError) as exc:
                return {"success": False, "error": str(exc)}

        async with self._send_lock:
            # Refresh identity for writes, even if a prior browser session was cached.
            self._cached_profile_urn = self.mailbox_public_id = None
            if recipients:
                conversation = await self.get_conversation_details(recipients[0])
                if not conversation.get("conversation_id"):
                    return conversation
                conversation_id = conversation["conversation_id"]

            match = _CONVERSATION_URN.fullmatch(conversation_id or "")
            if not match or not match[2].startswith("2-"):
                return {"success": False, "error": "Use a thread URN returned by get_conversations"}
            mailbox_urn = await self.get_mailbox_urn()
            if match[1] != mailbox_urn:
                return {"success": False, "error": "Conversation belongs to a different mailbox"}

            await self.rate_limiter.acquire()
            scraper = await self._get_headless_scraper()
            page = scraper._page
            thread_url = _thread_url(match[2])
            response = await page.goto(thread_url, wait_until="domcontentloaded", timeout=20000)
            if page.url != thread_url or response is None or not response.ok:
                return {"success": False, "error": "LinkedIn did not open the requested thread"}

            # Once the send starts, an exception or missing receipt means unknown delivery.
            # Retrying by another route could duplicate the message.
            try:
                if image:
                    result = await self._send_image(page, thread_url, text, image)
                    if result.get("success") is False:
                        return result
                else:
                    result = await scraper.api_fetch(
                        "https://www.linkedin.com/voyager/api/"
                        "voyagerMessagingDashMessengerMessages?action=createMessage",
                        headers={"Content-Type": "application/json"},
                        method="POST",
                        body={
                            "message": {
                                "body": {"attributes": [], "text": text},
                                "renderContentUnions": [],
                                "conversationUrn": conversation_id,
                                "originToken": str(uuid4()),
                            },
                            "mailboxUrn": mailbox_urn,
                            "trackingId": str(uuid4())[:16],
                            "dedupeByClientGeneratedToken": True,
                        },
                    )
                receipt = _mapping(result.get("value") or result)
                message = _mapping(receipt.get("message") or receipt)
                message_id = _text(message.get("entityUrn") or message.get("backendUrn"))
                if (
                    result.get("error")
                    or result.get("errors")
                    or result.get("success") is False
                    or result.get("status", 200) >= 400
                    or not message_id.startswith("urn:li:")
                    or message.get("conversationUrn", conversation_id) != conversation_id
                ):
                    raise LinkedInAPIError("No matching message receipt")
            except Exception:
                return {
                    "success": False,
                    "delivery_status": "unknown",
                    "error": "Delivery unconfirmed. Check LinkedIn before attempting another send.",
                    "conversation_id": conversation_id,
                }
            return {
                "success": True,
                "message": "Reply accepted by LinkedIn",
                "message_id": message_id,
                "conversation_id": conversation_id,
                "image_attached": bool(image),
            }

    # ==========================================================================
    # Search Methods
    # ==========================================================================

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type(LinkedInAPIError),
    )
    async def search_people(
        self,
        keywords: str | None = None,
        limit: int = 10,
        keyword_title: str | None = None,
        keyword_company: str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Search for people on LinkedIn.

        Args:
            keywords: General search keywords
            limit: Maximum results
            keyword_title: Filter by job title keywords
            keyword_company: Filter by company name keywords

        Returns:
            List of matching profiles
        """
        logger.info("Searching people", keywords=keywords, limit=limit)
        return await self._execute(
            self._client.search_people,
            keywords=keywords,
            limit=limit,
            keyword_title=keyword_title,
            keyword_company=keyword_company,
        )

    async def search_companies(
        self,
        keywords: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Search for companies."""
        logger.info("Searching companies", keywords=keywords, limit=limit)
        return await self._execute(
            self._client.search_companies,
            keywords=keywords,
            limit=limit,
        )

    # ==========================================================================
    # Company Methods
    # ==========================================================================

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type(LinkedInAPIError),
    )
    async def get_company(self, public_id: str) -> dict[str, Any]:
        """
        Get detailed company information.

        Args:
            public_id: Company's public identifier (from URL slug)

        Returns:
            Company details including description, industry, size, etc.
        """
        logger.info("Fetching company", public_id=public_id)
        return await self._execute(self._client.get_company, public_id)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type(LinkedInAPIError),
    )
    async def get_company_updates(
        self,
        public_id: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """
        Get recent posts/updates from a company.

        Args:
            public_id: Company's public identifier
            limit: Maximum number of updates to retrieve

        Returns:
            List of company posts/updates
        """
        logger.info("Fetching company updates", public_id=public_id, limit=limit)
        return await self._execute(
            self._client.get_company_updates,
            public_id,
            max_results=limit,
        )

    # ==========================================================================
    # Lead Generation Methods
    # ==========================================================================

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type(LinkedInAPIError),
    )
    async def get_profile_contact_info(self, public_id: str) -> dict[str, Any]:
        """
        Get contact information for a profile.

        Args:
            public_id: Profile's public identifier

        Returns:
            Contact info including email, phone, websites, etc.
        """
        logger.info("Fetching profile contact info", public_id=public_id)
        return await self._execute(self._client.get_profile_contact_info, public_id)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type(LinkedInAPIError),
    )
    async def get_profile_skills(self, public_id: str) -> list[dict[str, Any]]:
        """
        Get skills listed on a profile.

        Args:
            public_id: Profile's public identifier

        Returns:
            List of skills with endorsement counts
        """
        logger.info("Fetching profile skills", public_id=public_id)
        return await self._execute(self._client.get_profile_skills, public_id)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type(LinkedInAPIError),
    )
    async def get_school(self, public_id: str) -> dict[str, Any]:
        """
        Get school/university information.

        Args:
            public_id: School's public identifier

        Returns:
            School details
        """
        logger.info("Fetching school", public_id=public_id)
        return await self._execute(self._client.get_school, public_id)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type(LinkedInAPIError),
    )
    async def get_invitations(
        self,
        limit: int = 20,
        start: int = 0,
    ) -> list[dict[str, Any]]:
        """
        Get pending connection invitations.

        Args:
            limit: Maximum invitations to retrieve
            start: Pagination offset

        Returns:
            List of pending invitations
        """
        logger.info("Fetching invitations", limit=limit, start=start)
        return await self._execute(
            self._client.get_invitations,
            start=start,
            limit=limit,
        )

    async def send_invitation(
        self,
        profile_public_id: str,
        message: str | None = None,
    ) -> dict[str, Any]:
        """
        Send a connection invitation to a profile.

        Args:
            profile_public_id: Target profile's public ID
            message: Optional personalized message (max 300 chars)

        Returns:
            dict with success status and details
        """
        logger.info("Sending invitation", profile_id=profile_public_id)
        result = await self._execute(
            self._client.add_connection,
            profile_public_id,
            message=message,
        )

        # linkedin-api add_connection returns True on ERROR, False on success
        if result is True:
            return {
                "success": False,
                "error": "LinkedIn API returned an error. Connection invitation may not have been sent.",
            }

        return {
            "success": True,
            "message": "Connection invitation sent successfully",
            "profile_id": profile_public_id,
        }

    async def withdraw_invitation(self, invitation_id: str) -> dict[str, Any]:
        """
        Withdraw a pending connection invitation.

        Args:
            invitation_id: ID of the invitation to withdraw

        Returns:
            dict with success status and details
        """
        logger.info("Withdrawing invitation", invitation_id=invitation_id)
        result = await self._execute(
            self._client.remove_connection,
            invitation_id,
        )

        # linkedin-api remove_connection returns True on ERROR, False on success
        if result is True:
            return {
                "success": False,
                "error": "LinkedIn API returned an error. Invitation may not have been withdrawn.",
            }

        return {
            "success": True,
            "message": "Connection invitation withdrawn successfully",
            "invitation_id": invitation_id,
        }

    # ==========================================================================
    # Profile Enrichment Methods (for comprehensive profile data)
    # ==========================================================================

    async def get_profile_network_info(self, public_id: str) -> dict[str, Any]:
        """
        Get network information for a profile.

        Returns connections count, followers count, network distance, and followability.

        Args:
            public_id: Profile's public identifier

        Returns:
            Network info including connections, followers, distance
        """
        logger.info("Fetching profile network info", public_id=public_id)
        return await self._execute(self._client.get_profile_network_info, public_id)

    async def get_profile_member_badges(self, public_id: str) -> dict[str, Any]:
        """
        Get member badges for a profile (Premium, Creator, etc.).

        Args:
            public_id: Profile's public identifier

        Returns:
            Badge information
        """
        logger.info("Fetching profile badges", public_id=public_id)
        return await self._execute(self._client.get_profile_member_badges, public_id)

    async def get_profile_privacy_settings(self, public_id: str) -> dict[str, Any]:
        """
        Get privacy settings for a profile.

        Useful for understanding what data might be restricted.

        Args:
            public_id: Profile's public identifier

        Returns:
            Privacy settings data
        """
        logger.info("Fetching profile privacy settings", public_id=public_id)
        return await self._execute(self._client.get_profile_privacy_settings, public_id)

    async def get_profile_updates(
        self,
        public_id: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """
        Get activity updates for a profile.

        Args:
            public_id: Profile's public identifier
            limit: Maximum updates to retrieve

        Returns:
            List of profile activity updates
        """
        logger.info("Fetching profile updates", public_id=public_id, limit=limit)
        return await self._execute(
            self._client.get_profile_updates,
            public_id=public_id,
            max_results=limit,
        )

    # ==========================================================================
    # Job Search Methods
    # ==========================================================================

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type(LinkedInAPIError),
    )
    async def search_jobs(
        self,
        keywords: str | None = None,
        companies: list[str] | None = None,
        experience: list[str] | None = None,
        job_type: list[str] | None = None,
        job_title: list[str] | None = None,
        industries: list[str] | None = None,
        location_name: str | None = None,
        remote: list[str] | None = None,
        listed_at: int = 24 * 60 * 60,
        distance: int | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """
        Search for job postings on LinkedIn.

        Args:
            keywords: Search keywords
            companies: List of company URN IDs to filter by
            experience: Experience levels (1=Internship, 2=Entry, 3=Associate, 4=Mid-Senior, 5=Director, 6=Executive)
            job_type: Job types (F=Full-time, P=Part-time, C=Contract, T=Temporary, V=Volunteer, I=Internship)
            job_title: List of job title URN IDs
            industries: List of industry URN IDs
            location_name: Location name (e.g., "San Francisco Bay Area")
            remote: Remote options (1=On-site, 2=Remote, 3=Hybrid)
            listed_at: Max seconds since job was posted (default 24 hours)
            distance: Distance from location in miles
            limit: Maximum results to return

        Returns:
            List of matching job postings
        """
        logger.info("Searching jobs", keywords=keywords, limit=limit)
        return await self._execute(
            self._client.search_jobs,
            keywords=keywords,
            companies=companies,
            experience=experience,
            job_type=job_type,
            job_title=job_title,
            industries=industries,
            location_name=location_name,
            remote=remote,
            listed_at=listed_at,
            distance=distance,
            limit=limit,
        )

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type(LinkedInAPIError),
    )
    async def get_job(self, job_id: str) -> dict[str, Any]:
        """
        Get detailed information about a job posting.

        Args:
            job_id: LinkedIn job ID

        Returns:
            Job posting details including description, requirements, company info
        """
        logger.info("Fetching job details", job_id=job_id)
        return await self._execute(self._client.get_job, job_id)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type(LinkedInAPIError),
    )
    async def get_job_skills(self, job_id: str) -> list[dict[str, Any]]:
        """
        Get skills required for a job posting.

        Args:
            job_id: LinkedIn job ID

        Returns:
            List of required and preferred skills for the job
        """
        logger.info("Fetching job skills", job_id=job_id)
        return await self._execute(self._client.get_job_skills, job_id)

    # ==========================================================================
    # Profile Analytics Methods
    # ==========================================================================

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type(LinkedInAPIError),
    )
    async def get_current_profile_views(self) -> dict[str, Any]:
        """
        Get profile view statistics for the authenticated user.

        Returns:
            Profile view data including view count and viewer information
        """
        logger.info("Fetching profile views")
        return await self._execute(self._client.get_current_profile_views)

    # ==========================================================================
    # Additional Messaging Methods
    # ==========================================================================

    @staticmethod
    def _matches_recipient(participant: dict[str, Any], identifier: str) -> bool:
        """Match a complete public slug or exact profile URN, never a name or substring."""
        urn = _profile_urn(identifier)
        if urn or identifier.startswith("ACo"):
            return participant.get("profile_urn") == (urn or f"urn:li:fsd_profile:{identifier}")
        try:
            url = urlsplit(participant.get("profile_url") or "")
        except ValueError:
            return False
        if url.scheme != "https" or url.netloc not in {"www.linkedin.com", "linkedin.com"}:
            return False
        match = re.fullmatch(r"/in/([^/]+)/?", unquote(url.path))
        return bool(match and match[1].casefold() == identifier.casefold())

    async def get_conversation_details(self, profile_urn: str) -> dict[str, Any]:
        """Find exactly one recent non-group conversation with the requested profile."""
        matches = []
        for conversation in await self.get_conversations(limit=100):
            participants = conversation["participants"]
            others = [p for p in participants if p.get("is_self") is not True]
            if (
                conversation["is_group_chat"] is False
                and len(others) == 1
                and self._matches_recipient(others[0], profile_urn.strip())
            ):
                matches.append(conversation)
        if len(matches) == 1:
            return matches[0]
        return {
            "success": False,
            "error": (
                "Could not verify one recent direct conversation. Use an explicit conversation "
                "ID from get_conversations or start a new conversation in LinkedIn."
            ),
        }

    async def get_mailbox_counts(self) -> dict[str, Any]:
        """Get unread message counts for the user's mailbox.

        Returns:
            Dict with mailbox count data from LinkedIn's GraphQL API.
        """
        logger.info("Fetching mailbox counts via GraphQL")
        mailbox_urn = await self.get_mailbox_urn()
        variables = f"mailboxUrn:{mailbox_urn}"

        data = await self._graphql_fetch_async(
            query_id="messengerMailboxCounts.fc528a5a81a76dff212a4a3d2d48e84b",
            variables=variables,
        )

        return _mapping(data.get("data"))

    async def mark_conversation_as_seen(self, conversation_urn: str) -> dict[str, Any]:
        """
        Mark a conversation as seen/read.

        Args:
            conversation_urn: Conversation URN ID

        Returns:
            dict with success status
        """
        logger.info("Marking conversation as seen")
        self._ensure_initialized()
        result = await self._execute(self._client.mark_conversation_as_seen, conversation_urn)

        # linkedin-api returns True on ERROR, False on success
        if result is True:
            return {
                "success": False,
                "error": "LinkedIn API returned an error. Conversation may not have been marked as seen.",
            }

        return {
            "success": True,
            "message": "Conversation marked as seen",
            "conversation_urn": conversation_urn,
        }

    # ==========================================================================
    # Headless Browser Search & Feed Methods
    # ==========================================================================

    async def _headless_api_fetch(
        self, url: str, headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """Rate-limit browser reads and keep private request URLs out of errors."""
        await self.rate_limiter.acquire()
        scraper = await self._get_headless_scraper()
        try:
            result = await scraper.api_fetch(url, headers=headers)
            if not isinstance(result, dict):
                raise LinkedInAPIError("Unsupported LinkedIn response")
            return result
        except LinkedInAuthError:
            self._cached_profile_urn = self.mailbox_public_id = None
            raise
        except (LinkedInAPIError, LinkedInRateLimitError):
            raise
        except Exception as exc:
            # Browser exception details can contain private URNs and request URLs.
            message = str(exc).lower()
            if "429" in message or "rate limit" in message:
                raise LinkedInRateLimitError() from exc
            if any(word in message for word in ("401", "403", "login", "session expired")):
                self._cached_profile_urn = self.mailbox_public_id = None
                raise LinkedInAuthError("Sign in using linkedin-mcp-auth browser") from exc
            if "executable doesn't exist" in message:
                raise LinkedInAPIError(
                    "Executable doesn't exist. Run playwright install chromium"
                ) from exc
            raise LinkedInAPIError("LinkedIn browser request failed") from exc

    @staticmethod
    def _build_search_url(
        keywords: str,
        result_type: str,
        start: int = 0,
        extra_filters: list[tuple[str, str]] | None = None,
    ) -> str:
        """Build a Voyager search GraphQL URL.

        Args:
            keywords: Search query string.
            result_type: Result type filter (CONTENT, PEOPLE, COMPANIES).
            start: Pagination offset.
            extra_filters: Additional (key, value) filter pairs.

        Returns:
            Fully constructed search URL.
        """
        filters = [f"(key:resultType,value:List({result_type}))"]
        if extra_filters:
            for key, value in extra_filters:
                filters.append(f"(key:{key},value:List({value}))")
        filters_str = ",".join(filters)

        encoded_keywords = quote(keywords, safe="")

        variables = (
            f"(start:{start},origin:FACETED_SEARCH,"
            f"query:(keywords:{encoded_keywords},"
            f"flagshipSearchIntent:SEARCH_SRP,"
            f"queryParameters:List({filters_str}),"
            f"includeFiltersInResponse:false))"
        )
        query_id = "voyagerSearchDashClusters.b0928897b71bd00a5a7291755dcd64f0"
        return (
            f"https://www.linkedin.com/voyager/api/graphql"
            f"?variables={variables}&queryId={query_id}"
        )

    @staticmethod
    def _extract_search_results(data: dict[str, Any]) -> list[dict[str, Any]]:
        """Extract entity results from a Voyager search response.

        Args:
            data: Raw JSON response from the search endpoint.

        Returns:
            List of raw entityResult dicts.
        """
        results: list[dict[str, Any]] = []
        root = data.get("data", data)
        clusters = root.get("searchDashClustersByAll", {})
        for cluster in clusters.get("elements", []):
            for item_wrapper in cluster.get("items", []):
                item = item_wrapper.get("item", {})
                entity = item.get("entityResult")
                if entity:
                    results.append(entity)
        return results

    async def search_content(
        self,
        keywords: str,
        date_posted: str = "past-week",
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Search LinkedIn posts/content by keyword via headless browser.

        Args:
            keywords: Search query string.
            date_posted: Time filter - "past-24h", "past-week", "past-month", or "" for any.
            limit: Maximum results to return.

        Returns:
            List of normalized content result dicts.
        """
        logger.info("Searching content via headless browser", keywords=keywords, limit=limit)

        extra_filters: list[tuple[str, str]] = []
        if date_posted:
            extra_filters.append(("datePosted", date_posted))

        all_results: list[dict[str, Any]] = []
        start = 0
        page_size = min(limit, 20)

        while len(all_results) < limit:
            url = self._build_search_url(
                keywords=keywords,
                result_type="CONTENT",
                start=start,
                extra_filters=extra_filters,
            )
            data = await self._headless_api_fetch(url)
            entities = self._extract_search_results(data)

            if not entities:
                break

            for entity in entities:
                if len(all_results) >= limit:
                    break
                all_results.append(self._normalize_content_result(entity))

            start += page_size

        logger.info("Content search completed", count=len(all_results))
        return all_results

    @staticmethod
    def _normalize_content_result(entity: dict[str, Any]) -> dict[str, Any]:
        """Normalize a content search entity into a clean dict.

        Args:
            entity: Raw entityResult from the search response.

        Returns:
            Normalized dict with title, text_preview, author info, and metrics.
        """
        title_obj = entity.get("title", {})
        summary_obj = entity.get("summary", {})
        nav_url = entity.get("navigationUrl", "")

        reactions_count = 0
        comments_count = 0
        reposts_count = 0

        # Try to extract metrics from insights or socialActivityCounts
        social_counts = entity.get("socialActivityCountsInsight", {})
        if social_counts:
            reactions_count = social_counts.get("numLikes", 0)
            comments_count = social_counts.get("numComments", 0)
            reposts_count = social_counts.get("numShares", 0)

        # Extract author from actorNavigationContext or primarySubtitle
        actor = entity.get("actorNavigationContext", {})
        author_name = actor.get("title", "")
        author_headline = ""
        primary_subtitle = entity.get("primarySubtitle", {})
        if primary_subtitle:
            author_headline = primary_subtitle.get("text", "")

        # If no author from actor, try title for name
        if not author_name:
            secondary = entity.get("secondarySubtitle", {})
            if secondary:
                author_name = secondary.get("text", "")

        return {
            "title": title_obj.get("text", "") if isinstance(title_obj, dict) else str(title_obj),
            "text_preview": summary_obj.get("text", "") if isinstance(summary_obj, dict) else str(summary_obj),
            "author_name": author_name,
            "author_headline": author_headline,
            "url": nav_url,
            "reactions_count": reactions_count,
            "comments_count": comments_count,
            "reposts_count": reposts_count,
            "posted_at": entity.get("actorNavigationContext", {}).get("subtitle", ""),
        }

    async def get_feed_posts_headless(self, limit: int = 20) -> list[dict[str, Any]]:
        """Get the authenticated user's feed via headless browser.

        Falls back to this when the linkedin-api get_feed_posts method fails.

        Args:
            limit: Maximum number of feed posts to return.

        Returns:
            List of raw feed post dicts from the Voyager API.
        """
        logger.info("Fetching feed via headless browser", limit=limit)

        url = (
            "https://www.linkedin.com/voyager/api/graphql"
            f"?variables=(count:{limit},start:0)"
            "&queryId=voyagerFeedDashTimeline"
            ".d805e081daaa77c0cd24e75e44580fa8"
        )

        data = await self._headless_api_fetch(url)

        # Parse feed response
        root = data.get("data", data)
        timeline = root.get("feedDashTimelineByType", root.get("*elements", {}))
        elements = []
        if isinstance(timeline, dict):
            elements = timeline.get("elements", [])
        elif isinstance(timeline, list):
            elements = timeline

        posts: list[dict[str, Any]] = []
        for el in elements:
            if len(posts) >= limit:
                break
            posts.append(el)

        logger.info("Feed fetched via headless browser", count=len(posts))
        return posts

    async def search_people_headless(
        self,
        keywords: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Search for people via headless browser.

        Args:
            keywords: Search query string.
            limit: Maximum results to return.

        Returns:
            List of normalized people search results.
        """
        logger.info("Searching people via headless browser", keywords=keywords, limit=limit)

        all_results: list[dict[str, Any]] = []
        start = 0
        page_size = min(limit, 10)

        while len(all_results) < limit:
            url = self._build_search_url(
                keywords=keywords,
                result_type="PEOPLE",
                start=start,
            )
            data = await self._headless_api_fetch(url)
            entities = self._extract_search_results(data)

            if not entities:
                break

            for entity in entities:
                if len(all_results) >= limit:
                    break
                all_results.append(self._normalize_people_result(entity))

            start += page_size

        logger.info("People search via headless completed", count=len(all_results))
        return all_results

    @staticmethod
    def _normalize_people_result(entity: dict[str, Any]) -> dict[str, Any]:
        """Normalize a people search entity into a clean dict."""
        title_obj = entity.get("title", {})
        name = title_obj.get("text", "") if isinstance(title_obj, dict) else str(title_obj)

        primary_subtitle = entity.get("primarySubtitle", {})
        headline = primary_subtitle.get("text", "") if isinstance(primary_subtitle, dict) else ""

        secondary_subtitle = entity.get("secondarySubtitle", {})
        location = secondary_subtitle.get("text", "") if isinstance(secondary_subtitle, dict) else ""

        nav_url = entity.get("navigationUrl", "")
        entity_urn = entity.get("entityUrn", "")

        return {
            "name": name,
            "headline": headline,
            "location": location,
            "profile_url": nav_url,
            "urn": entity_urn,
        }

    async def search_companies_headless(
        self,
        keywords: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Search for companies via headless browser.

        Args:
            keywords: Search query string.
            limit: Maximum results to return.

        Returns:
            List of normalized company search results.
        """
        logger.info("Searching companies via headless browser", keywords=keywords, limit=limit)

        all_results: list[dict[str, Any]] = []
        start = 0
        page_size = min(limit, 10)

        while len(all_results) < limit:
            url = self._build_search_url(
                keywords=keywords,
                result_type="COMPANIES",
                start=start,
            )
            data = await self._headless_api_fetch(url)
            entities = self._extract_search_results(data)

            if not entities:
                break

            for entity in entities:
                if len(all_results) >= limit:
                    break
                all_results.append(self._normalize_company_result(entity))

            start += page_size

        logger.info("Company search via headless completed", count=len(all_results))
        return all_results

    @staticmethod
    def _normalize_company_result(entity: dict[str, Any]) -> dict[str, Any]:
        """Normalize a company search entity into a clean dict."""
        title_obj = entity.get("title", {})
        name = title_obj.get("text", "") if isinstance(title_obj, dict) else str(title_obj)

        primary_subtitle = entity.get("primarySubtitle", {})
        industry = primary_subtitle.get("text", "") if isinstance(primary_subtitle, dict) else ""

        secondary_subtitle = entity.get("secondarySubtitle", {})
        info = secondary_subtitle.get("text", "") if isinstance(secondary_subtitle, dict) else ""

        summary_obj = entity.get("summary", {})
        description = summary_obj.get("text", "") if isinstance(summary_obj, dict) else ""

        nav_url = entity.get("navigationUrl", "")
        entity_urn = entity.get("entityUrn", "")

        return {
            "name": name,
            "industry": industry,
            "info": info,
            "description": description,
            "company_url": nav_url,
            "urn": entity_urn,
        }

    # ==========================================================================
    # Utility Methods
    # ==========================================================================

    @property
    def rate_limit_remaining(self) -> int:
        """Get remaining API calls in current window."""
        return self.rate_limiter.remaining

    async def close(self) -> None:
        """Close the client, headless scraper, and save session."""
        if self._headless_scraper:
            try:
                await self._headless_scraper.close()
            except Exception as e:
                logger.warning("Failed to close headless scraper", error=str(e))
            self._headless_scraper = None
        self._cached_profile_urn = self.mailbox_public_id = None
        await self._save_cookies()
        logger.info("LinkedIn client closed")
