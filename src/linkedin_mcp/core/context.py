"""
Application context for dependency injection.

Provides a centralized container for all services and shared state.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from anyio import CancelScope

if TYPE_CHECKING:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from playwright.async_api import Browser, BrowserContext, Playwright
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from linkedin_mcp.config.settings import Settings
    from linkedin_mcp.services.browser import BrowserAutomation
    from linkedin_mcp.services.linkedin.ad_library_client import LinkedInAdLibraryClient
    from linkedin_mcp.services.linkedin.client import LinkedInClient
    from linkedin_mcp.services.linkedin.data_provider import LinkedInDataProvider
    from linkedin_mcp.services.linkedin.fresh_data_client import FreshLinkedInDataClient
    from linkedin_mcp.services.linkedin.marketing_client import LinkedInMarketingClient
    from linkedin_mcp.services.linkedin.official_client import LinkedInOfficialClient
    from linkedin_mcp.services.linkedin.professional_network_data_client import (
        ProfessionalNetworkDataClient,
    )


@dataclass
class AppContext:
    """
    Application context containing all shared services and state.

    This dataclass serves as a dependency injection container,
    providing access to all initialized services throughout the application.

    Attributes:
        settings: Application configuration
        linkedin_client: Unofficial LinkedIn API client
        db_engine: SQLAlchemy async engine
        scheduler: APScheduler instance for scheduled posts
        browser: Playwright browser instance
        browser_context: Playwright browser context with persistent state
        metadata: Additional runtime metadata
    """

    # Configuration
    settings: "Settings"

    # LinkedIn API client (tomquirk/linkedin-api) - Unofficial, less reliable
    linkedin_client: "LinkedInClient | None" = None

    # One browser page per server. Serialize navigation, identity checks and sends.
    messaging_client: "LinkedInClient | None" = None
    messaging_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    inbox_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    # LinkedIn Official API client (OAuth 2.0) - Official, reliable for basic profile
    official_client: "LinkedInOfficialClient | None" = None

    # LinkedIn Marketing API client (Community Management) - Official, for org lookup
    marketing_client: "LinkedInMarketingClient | None" = None

    # LinkedIn Ad Library API client - Official, for ad transparency/research
    ad_library_client: "LinkedInAdLibraryClient | None" = None

    # Fresh LinkedIn Data API client (RapidAPI) - Third-party, for search (FALLBACK)
    fresh_data_client: "FreshLinkedInDataClient | None" = None

    # Professional Network Data API client (RapidAPI) - Third-party, PRIMARY (55 endpoints)
    pnd_client: "ProfessionalNetworkDataClient | None" = None

    # LinkedIn Data Provider with automatic fallback (primary → marketing → fresh_data → enhanced → headless)
    data_provider: "LinkedInDataProvider | None" = None

    # Database
    db_engine: "AsyncEngine | None" = None

    # Scheduler
    scheduler: "AsyncIOScheduler | None" = None

    # The profile browser is independent of the dedicated messaging browser.
    playwright: "Playwright | None" = None
    browser_automation: "BrowserAutomation | None" = None
    browser: "Browser | None" = None
    browser_context: "BrowserContext | None" = None

    # Runtime metadata
    metadata: dict[str, Any] = field(default_factory=dict)

    # State flags
    _initialized: bool = field(default=False, repr=False)
    _shutting_down: bool = field(default=False, repr=False)

    @asynccontextmanager
    async def messaging(self) -> AsyncIterator["LinkedInClient"]:
        """Use the signed-in browser without initializing the legacy cookie client."""
        from linkedin_mcp.services.linkedin.client import LinkedInClient

        if not self.settings.features.messaging_enabled:
            raise ValueError("Messaging is disabled by FEATURE_MESSAGING_ENABLED")
        async with self.messaging_lock:
            if self.is_shutting_down:
                raise RuntimeError("Server is shutting down")
            if self.messaging_client is None:
                self.messaging_client = LinkedInClient(
                    rate_limit=self.settings.rate_limit.requests_per_minute * 60
                )
            try:
                yield self.messaging_client
            except BaseException:
                # Do not cache a failed login or a page in an uncertain state.
                client, self.messaging_client = self.messaging_client, None
                with CancelScope(shield=True), suppress(Exception):
                    await client.close()
                raise

    @property
    def is_initialized(self) -> bool:
        """Check if context has been fully initialized."""
        return self._initialized

    @property
    def is_shutting_down(self) -> bool:
        """Check if context is in shutdown state."""
        return self._shutting_down

    @property
    def has_linkedin_client(self) -> bool:
        """Check if LinkedIn client (unofficial) is available."""
        return self.linkedin_client is not None

    @property
    def has_official_client(self) -> bool:
        """Check if LinkedIn Official API client is available."""
        return self.official_client is not None and self.official_client.is_authenticated

    @property
    def has_marketing_client(self) -> bool:
        """Check if LinkedIn Marketing API client (Community Management) is available."""
        return self.marketing_client is not None

    @property
    def has_ad_library_client(self) -> bool:
        """Check if LinkedIn Ad Library API client is available."""
        return self.ad_library_client is not None

    @property
    def has_fresh_data_client(self) -> bool:
        """Check if Fresh LinkedIn Data API client (RapidAPI) is available."""
        return self.fresh_data_client is not None

    @property
    def has_pnd_client(self) -> bool:
        """Check if Professional Network Data API client (RapidAPI) is available."""
        return self.pnd_client is not None

    @property
    def has_database(self) -> bool:
        """Check if database is available."""
        return self.db_engine is not None

    @property
    def has_scheduler(self) -> bool:
        """Check if scheduler is available and enabled."""
        return self.scheduler is not None and self.settings.scheduler.enabled

    @property
    def has_browser(self) -> bool:
        """Check if browser automation is available."""
        return (
            self.browser is not None
            and self.browser_context is not None
            and self.settings.features.browser_fallback
        )

    @property
    def has_data_provider(self) -> bool:
        """Check if data provider with fallback is available."""
        return self.data_provider is not None

    def get_db_session(self) -> "AsyncSession":
        """
        Create a new database session.

        Returns:
            AsyncSession: A new SQLAlchemy async session

        Raises:
            RuntimeError: If database is not initialized
        """
        if self.db_engine is None:
            raise RuntimeError("Database not initialized")

        from sqlalchemy.ext.asyncio import AsyncSession

        return AsyncSession(self.db_engine, expire_on_commit=False)

    def mark_initialized(self) -> None:
        """Mark the context as fully initialized."""
        self._initialized = True

    def mark_shutting_down(self) -> None:
        """Mark the context as shutting down."""
        self._shutting_down = True

    def set_metadata(self, key: str, value: Any) -> None:
        """Set a metadata value."""
        self.metadata[key] = value

    def get_metadata(self, key: str, default: Any = None) -> Any:
        """Get a metadata value with optional default."""
        return self.metadata.get(key, default)


# Global context instance (set during lifespan)
_app_context: AppContext | None = None


def get_context() -> AppContext:
    """
    Get the current application context.

    Returns:
        AppContext: The current application context

    Raises:
        RuntimeError: If context has not been initialized
    """
    if _app_context is None:
        raise RuntimeError(
            "Application context not initialized. Ensure the server lifespan has started."
        )
    return _app_context


def set_context(context: AppContext) -> None:
    """
    Set the global application context.

    Args:
        context: The AppContext instance to set as global
    """
    global _app_context
    _app_context = context


def clear_context() -> None:
    """Clear the global application context."""
    global _app_context
    _app_context = None
