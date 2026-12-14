"""Playwright browser transport with an explicit, local LinkedIn sign-in."""

import asyncio
import json
import random
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile
from types import TracebackType
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import urlsplit

from playwright.async_api import Browser, BrowserContext, Page, Playwright, async_playwright

from linkedin_mcp.core.exceptions import BrowserAutomationError, LinkedInAuthError
from linkedin_mcp.core.logging import get_logger

if TYPE_CHECKING:
    # Playwright does not re-export the add_cookies input type in its public API.
    from playwright._impl._api_structures import SetCookieParam

logger = get_logger(__name__)


def _on_feed(url: str) -> bool:
    location = urlsplit(url)
    return (
        location.scheme == "https"
        and location.netloc == "www.linkedin.com"
        and location.path.rstrip("/") in {"/feed", "/feed/foryou", "/feed/following"}
    )


async def save_storage_state(context: BrowserContext, destination: Path) -> None:
    """Atomically replace sensitive Playwright data with an owner-only file."""
    state = await context.storage_state()
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=destination.parent, delete=False) as temp:
        path = Path(temp.name)
        try:
            json.dump(state, temp)
            temp.close()
            path.replace(destination)
        finally:
            path.unlink(missing_ok=True)


class HeadlessLinkedInScraper:
    """Only the explicit login command may open a visible window or save a login."""

    DEFAULT_SESSION_DIR = Path.home() / ".linkedin-mcp" / "browser-session"

    def __init__(
        self,
        session_dir: str | Path | None = None,
        headless: bool = True,
        *,
        interactive: bool = False,
        persist_session: bool = True,
    ) -> None:
        self.session_dir = Path(session_dir) if session_dir else self.DEFAULT_SESSION_DIR
        self.headless = headless
        self.interactive = interactive
        self.persist_session = persist_session
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._initialized = False
        self._authenticated = False

    @property
    def page(self) -> Page:
        if self._page is None:
            raise BrowserAutomationError("LinkedIn browser page is not initialized")
        return self._page

    @property
    def context(self) -> BrowserContext:
        if self._context is None:
            raise BrowserAutomationError("LinkedIn browser context is not initialized")
        return self._context

    @property
    def session_path(self) -> Path:
        return self.session_dir / "session.json"

    async def initialize(self, headless: bool | None = None) -> None:
        """Use an isolated context, never a running Chrome profile."""
        if self._initialized:
            return
        try:
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(
                headless=self.headless if headless is None else headless,
            )
            saved = self.persist_session and self.session_path.is_file() and not self.interactive
            self._context = await self._browser.new_context(
                viewport={"width": 1440, "height": 900},
                storage_state=str(self.session_path) if saved else None,
            )
            self._page = await self._context.new_page()
            self._initialized = True
        except BaseException:
            await self.close()
            raise

    async def ensure_authenticated(self) -> bool:
        """Verify a saved session, failing promptly on login walls or checkpoints."""
        if self._authenticated:
            return True

        if self.interactive:
            await self.initialize(headless=False)
            await self.page.goto(
                "https://www.linkedin.com/login", wait_until="domcontentloaded", timeout=30000
            )
            await self.page.wait_for_url(_on_feed, wait_until="domcontentloaded", timeout=180000)
        else:
            if not self._initialized and not self.session_path.is_file():
                raise LinkedInAuthError("Sign in using linkedin-mcp-auth browser")
            await self.initialize()
            response = await self.page.goto(
                "https://www.linkedin.com/feed/", wait_until="domcontentloaded", timeout=20000
            )
            if not response or not response.ok:
                raise BrowserAutomationError("Could not check LinkedIn session")
        if not _on_feed(self.page.url):
            raise LinkedInAuthError("Session expired or challenged. Run linkedin-mcp-auth browser")
        if self.interactive and self.persist_session:
            await save_storage_state(self.context, self.session_path)
        self._authenticated = True
        return True

    async def set_cookies(
        self,
        li_at: str,
        jsessionid: str | None = None,
    ) -> None:
        """
        Set LinkedIn session cookies.

        Args:
            li_at: LinkedIn session token (required)
            jsessionid: JSESSIONID token (optional but recommended)
        """
        if not self._initialized:
            await self.initialize()

        cookies: list[SetCookieParam] = [
            {
                "name": "li_at",
                "value": li_at,
                "domain": ".linkedin.com",
                "path": "/",
                "httpOnly": True,
                "secure": True,
            },
        ]

        if jsessionid:
            # JSESSIONID needs quotes in value
            jsessionid_value = jsessionid if jsessionid.startswith('"') else f'"{jsessionid}"'
            cookies.append(
                {
                    "name": "JSESSIONID",
                    "value": jsessionid_value,
                    "domain": ".linkedin.com",
                    "path": "/",
                }
            )

        await self.context.add_cookies(cookies)
        logger.info("LinkedIn cookies configured")

    async def _human_delay(
        self,
        min_ms: int = 500,
        max_ms: int = 2000,
    ) -> None:
        """Add human-like random delay."""
        delay = random.randint(min_ms, max_ms) / 1000
        await asyncio.sleep(delay)

    async def _scroll_naturally(self, times: int = 3) -> None:
        """Scroll page in human-like manner."""
        for _ in range(times):
            scroll_amount = random.randint(200, 600)
            await self.page.evaluate(f"window.scrollBy(0, {scroll_amount})")
            await self._human_delay(300, 800)

    async def close(self) -> None:
        """Do not overwrite the last known good login during cleanup."""
        self._authenticated = False
        self._initialized = False
        if self._context:
            with suppress(Exception):
                await self._context.close()
        if self._browser:
            with suppress(Exception):
                await self._browser.close()
        if self._playwright:
            with suppress(Exception):
                await self._playwright.stop()
        self._playwright = self._context = self._browser = self._page = None

    async def __aenter__(self) -> Self:
        await self.initialize()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    # =========================================================================
    # API Fetch - Browser-based API transport
    # =========================================================================

    async def api_fetch(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        method: str = "GET",
        body: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Make an API call through the browser context.

        Uses page.evaluate() to make fetch() calls from within the authenticated
        browser session. Never automatically retry writes.

        Args:
            url: Full URL or path (e.g., '/voyager/api/me')
            headers: Additional headers to include
            method: HTTP method (default: GET)
            body: JSON body for POST/PUT requests (will be serialized)

        Returns:
            Parsed JSON response dict

        Raises:
            BrowserAutomationError: On network or auth errors
        """
        # Ensure browser is initialized and authenticated
        await self.ensure_authenticated()

        if url.startswith("/"):
            url = f"https://www.linkedin.com{url}"
        if any(
            urlsplit(u).scheme != "https" or urlsplit(u).netloc != "www.linkedin.com"
            for u in (self.page.url, url)
        ):
            raise BrowserAutomationError("Expected a LinkedIn page and endpoint")

        extra_headers = headers or {}

        js_function = """
            async (config) => {
                try {
                    const csrf = document.cookie.split(';').map(c => c.trim())
                        .find(c => c.startsWith('JSESSIONID='))
                        ?.split('=').slice(1).join('=').replace(/"/g, '') || '';

                    const headers = {
                        'csrf-token': csrf,
                        'X-Restli-Protocol-Version': '2.0.0',
                        'X-Li-Lang': 'en_US',
                        ...config.headers
                    };

                    const fetchOpts = {
                        method: config.method,
                        headers,
                        credentials: 'include',
                        redirect: 'error',
                        signal: AbortSignal.timeout(20000)
                    };
                    if (config.body) {
                        fetchOpts.body = JSON.stringify(config.body);
                    }

                    const resp = await fetch(config.url, fetchOpts);

                    let data;
                    const contentType = resp.headers.get('content-type') || '';
                    if (contentType.includes('json') || contentType.includes('graphql')) {
                        data = await resp.json();
                    } else {
                        data = { _raw: await resp.text() };
                    }

                    return {
                        status: resp.status,
                        ok: resp.ok,
                        data: data
                    };
                } catch (err) {
                    return {
                        status: 0,
                        ok: false,
                        data: null,
                        error: err.message || String(err)
                    };
                }
            }
        """

        config = {"url": url, "method": method, "headers": extra_headers}
        if body is not None:
            config["body"] = body

        try:
            result = await self.page.evaluate(js_function, config)
        except Exception:
            raise BrowserAutomationError("LinkedIn browser request failed") from None
        if not isinstance(result, dict):
            raise BrowserAutomationError("Malformed LinkedIn response")

        status = result.get("status", 0)
        if status == 401:
            self._authenticated = False
            raise LinkedInAuthError("Session expired. Run linkedin-mcp-auth browser")
        if not result.get("ok"):
            raise BrowserAutomationError(
                f"Browser fetch returned status {status}",
                details={"method": method, "status": status},
            )
        data = result.get("data")
        if not isinstance(data, dict) or "_raw" in data:
            raise BrowserAutomationError("LinkedIn did not return the expected JSON object")
        return data

    # =========================================================================
    # Profile Methods
    # =========================================================================

    async def get_profile(self, public_id: str) -> dict[str, Any]:
        """
        Get LinkedIn profile data by scraping the profile page.

        Args:
            public_id: LinkedIn public ID (e.g., "johndoe")

        Returns:
            Profile data dictionary
        """
        if not self._initialized:
            await self.initialize()

        url = f"https://www.linkedin.com/in/{public_id}/"

        logger.info("Scraping profile", public_id=public_id)

        await self._human_delay(1000, 2000)
        await self.page.goto(url, wait_until="networkidle", timeout=30000)
        await self._human_delay(1500, 3000)
        await self._scroll_naturally(2)

        # Check if we got redirected to login
        if "login" in self.page.url.lower() or "authwall" in self.page.url.lower():
            raise LinkedInAuthError(
                "Session expired - redirected to login page",
                details={"suggestion": "Refresh cookies with linkedin-mcp-auth extract-cookies"},
            )

        # Extract profile data from page
        profile = await self.page.evaluate("""
            () => {
                const data = {};

                // Name
                const nameEl = document.querySelector('h1.text-heading-xlarge');
                if (nameEl) data.name = nameEl.textContent.trim();

                // Headline
                const headlineEl = document.querySelector('div.text-body-medium.break-words');
                if (headlineEl) data.headline = headlineEl.textContent.trim();

                // Location
                const locationEl = document.querySelector('span.text-body-small.inline.t-black--light.break-words');
                if (locationEl) data.location = locationEl.textContent.trim();

                // Connections count
                const connectionsEl = document.querySelector('a[href*="/connections/"] span.t-bold');
                if (connectionsEl) {
                    const text = connectionsEl.textContent.trim();
                    const match = text.match(/([\\d,]+)/);
                    if (match) data.connections = parseInt(match[1].replace(/,/g, ''));
                }

                // Profile photo
                const photoEl = document.querySelector('img.pv-top-card-profile-picture__image');
                if (photoEl) data.profile_photo = photoEl.src;

                // About section
                const aboutSection = document.querySelector('#about');
                if (aboutSection) {
                    const aboutText = aboutSection.parentElement.querySelector('.inline-show-more-text span[aria-hidden="true"]');
                    if (aboutText) data.about = aboutText.textContent.trim();
                }

                // Current position
                const experienceSection = document.querySelector('#experience');
                if (experienceSection) {
                    const firstPosition = experienceSection.parentElement.querySelector('.pvs-entity');
                    if (firstPosition) {
                        const titleEl = firstPosition.querySelector('.t-bold span[aria-hidden="true"]');
                        const companyEl = firstPosition.querySelector('.t-14.t-normal span[aria-hidden="true"]');
                        if (titleEl) data.current_position = titleEl.textContent.trim();
                        if (companyEl) data.current_company = companyEl.textContent.trim();
                    }
                }

                data.public_id = location.pathname.split('/in/')[1]?.replace('/', '') || '';
                data.url = location.href;

                return data;
            }
        """)

        return {"success": True, "profile": profile, "source": "headless_scraper"}

    # =========================================================================
    # Search Methods
    # =========================================================================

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
            keywords: Search keywords
            limit: Maximum results to return
            keyword_title: Filter by job title
            keyword_company: Filter by company

        Returns:
            List of search results
        """
        if not self._initialized:
            await self.initialize()

        # Build search URL
        params = ["searchId=", "origin=GLOBAL_SEARCH_HEADER"]
        if keywords:
            params.append(f"keywords={keywords}")
        if keyword_title:
            params.append(f"titleFreeText={keyword_title}")
        if keyword_company:
            params.append(f"company={keyword_company}")

        search_url = f"https://www.linkedin.com/search/results/people/?{'&'.join(params)}"

        logger.info("Searching people", keywords=keywords, limit=limit)

        await self._human_delay()
        await self.page.goto(search_url, wait_until="networkidle", timeout=30000)
        await self._human_delay(2000, 4000)

        # Check for login redirect
        if "login" in self.page.url.lower():
            raise LinkedInAuthError("Session expired - redirected to login")

        results: list[dict[str, str]] = []
        pages_scraped = 0
        max_pages = min(limit // 10 + 1, 5)  # Max 5 pages

        while len(results) < limit and pages_scraped < max_pages:
            await self._scroll_naturally(3)
            await self._human_delay(1000, 2000)

            # Extract results from current page
            page_results = await self.page.evaluate("""
                () => {
                    const results = [];
                    const items = document.querySelectorAll('.reusable-search__result-container');

                    items.forEach(item => {
                        const nameEl = item.querySelector('.entity-result__title-text a span[aria-hidden="true"]');
                        const headlineEl = item.querySelector('.entity-result__primary-subtitle');
                        const locationEl = item.querySelector('.entity-result__secondary-subtitle');
                        const linkEl = item.querySelector('.entity-result__title-text a');

                        if (nameEl && nameEl.textContent.trim()) {
                            const link = linkEl ? linkEl.href : '';
                            let publicId = '';
                            if (link.includes('/in/')) {
                                publicId = link.split('/in/')[1].split('/')[0].split('?')[0];
                            }

                            results.push({
                                name: nameEl.textContent.trim(),
                                headline: headlineEl ? headlineEl.textContent.trim() : '',
                                location: locationEl ? locationEl.textContent.trim() : '',
                                profile_url: link,
                                public_id: publicId,
                            });
                        }
                    });

                    return results;
                }
            """)

            # Add unique results
            for result in page_results:
                if result not in results and result.get("name"):
                    results.append(result)

            pages_scraped += 1

            if len(results) >= limit:
                break

            # Try to go to next page
            next_button = await self.page.query_selector('button[aria-label="Next"]')
            if next_button:
                try:
                    await next_button.click()
                    await self._human_delay(2000, 4000)
                except Exception:
                    break
            else:
                break

        return results[:limit]

    # =========================================================================
    # Feed Methods
    # =========================================================================

    async def get_feed(self, limit: int = 10) -> list[dict[str, Any]]:
        """
        Get LinkedIn feed posts.

        Args:
            limit: Maximum posts to return

        Returns:
            List of feed posts
        """
        if not self._initialized:
            await self.initialize()

        logger.info("Scraping feed", limit=limit)

        await self._human_delay()
        await self.page.goto(
            "https://www.linkedin.com/feed/",
            wait_until="networkidle",
            timeout=30000,
        )
        await self._human_delay(2000, 4000)

        # Check for login redirect
        if "login" in self.page.url.lower():
            raise LinkedInAuthError("Session expired - redirected to login")

        posts: list[dict[str, str | int]] = []
        scroll_attempts = 0
        max_scrolls = min(limit // 3 + 2, 15)

        while len(posts) < limit and scroll_attempts < max_scrolls:
            await self._scroll_naturally(2)
            await self._human_delay(1500, 3000)

            # Extract posts
            page_posts = await self.page.evaluate("""
                () => {
                    const posts = [];
                    const items = document.querySelectorAll('.feed-shared-update-v2');

                    items.forEach(item => {
                        try {
                            const authorEl = item.querySelector('.update-components-actor__name span[aria-hidden="true"]');
                            const contentEl = item.querySelector('.feed-shared-update-v2__description');
                            const likesEl = item.querySelector('.social-details-social-counts__reactions-count');
                            const commentsEl = item.querySelector('[data-test-id="social-actions__comments"]');

                            // Get post ID/URN from data attributes if available
                            const urn = item.getAttribute('data-urn') || '';

                            if (authorEl) {
                                posts.push({
                                    author: authorEl.textContent.trim(),
                                    content: contentEl ? contentEl.textContent.trim().substring(0, 1000) : '',
                                    likes: likesEl ? parseInt(likesEl.textContent.replace(/[^0-9]/g, '')) || 0 : 0,
                                    comments: commentsEl ? parseInt(commentsEl.textContent.replace(/[^0-9]/g, '')) || 0 : 0,
                                    urn: urn,
                                });
                            }
                        } catch (e) {
                            // Skip problematic posts
                        }
                    });

                    return posts;
                }
            """)

            # Add unique posts
            existing_urns = {p.get("urn") for p in posts if p.get("urn")}
            for post in page_posts:
                if post.get("author") and post.get("urn") not in existing_urns:
                    posts.append(post)
                    if post.get("urn"):
                        existing_urns.add(post["urn"])

            scroll_attempts += 1

        return posts[:limit]

    # =========================================================================
    # Connections Methods
    # =========================================================================

    async def get_connections(self, limit: int = 50) -> list[dict[str, Any]]:
        """
        Get user's LinkedIn connections.

        Args:
            limit: Maximum connections to return

        Returns:
            List of connections
        """
        if not self._initialized:
            await self.initialize()

        logger.info("Scraping connections", limit=limit)

        await self._human_delay()
        await self.page.goto(
            "https://www.linkedin.com/mynetwork/invite-connect/connections/",
            wait_until="networkidle",
            timeout=30000,
        )
        await self._human_delay(2000, 4000)

        # Check for login redirect
        if "login" in self.page.url.lower():
            raise LinkedInAuthError("Session expired - redirected to login")

        connections: list[dict[str, str]] = []
        scroll_attempts = 0
        max_scrolls = min(limit // 10 + 2, 20)

        while len(connections) < limit and scroll_attempts < max_scrolls:
            await self._scroll_naturally(3)
            await self._human_delay(1000, 2000)

            # Extract connections
            page_connections = await self.page.evaluate("""
                () => {
                    const connections = [];
                    const items = document.querySelectorAll('.mn-connection-card');

                    items.forEach(item => {
                        const nameEl = item.querySelector('.mn-connection-card__name');
                        const headlineEl = item.querySelector('.mn-connection-card__occupation');
                        const linkEl = item.querySelector('a.mn-connection-card__link');

                        if (nameEl) {
                            const link = linkEl ? linkEl.href : '';
                            let publicId = '';
                            if (link.includes('/in/')) {
                                publicId = link.split('/in/')[1].split('/')[0].split('?')[0];
                            }

                            connections.push({
                                name: nameEl.textContent.trim(),
                                headline: headlineEl ? headlineEl.textContent.trim() : '',
                                profile_url: link,
                                public_id: publicId,
                            });
                        }
                    });

                    return connections;
                }
            """)

            # Add unique connections
            existing_ids = {c.get("public_id") for c in connections if c.get("public_id")}
            for conn in page_connections:
                if conn.get("public_id") and conn["public_id"] not in existing_ids:
                    connections.append(conn)
                    existing_ids.add(conn["public_id"])

            scroll_attempts += 1

        return connections[:limit]


# =============================================================================
# Factory function
# =============================================================================


async def create_headless_scraper(
    li_at: str,
    jsessionid: str | None = None,
    session_dir: str | Path = "./data/linkedin_browser_session",
) -> HeadlessLinkedInScraper:
    """
    Factory function to create and initialize a headless LinkedIn scraper.

    This scraper works completely in the background without any visible
    browser window, making it suitable for MCP server usage.

    Args:
        li_at: LinkedIn session cookie (required)
        jsessionid: JSESSIONID cookie (optional but recommended)
        session_dir: Directory for browser session persistence

    Returns:
        Initialized HeadlessLinkedInScraper

    Example:
        scraper = await create_headless_scraper(
            li_at="AQE...",
            jsessionid="ajax:123...",
        )
        profile = await scraper.get_profile("williamhgates")
        await scraper.close()
    """
    scraper = HeadlessLinkedInScraper(
        session_dir=session_dir,
        headless=True,
    )

    await scraper.initialize()
    await scraper.set_cookies(li_at, jsessionid)

    return scraper
