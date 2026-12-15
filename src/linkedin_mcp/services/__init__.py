"""Keep offline triage importable without a browser, a client or any dependencies."""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from linkedin_mcp.services.cache import CacheService, cached, get_cache, set_cache
    from linkedin_mcp.services.linkedin import LinkedInClient, RateLimiter

__all__ = [
    "CacheService",
    "LinkedInClient",
    "RateLimiter",
    "cached",
    "get_cache",
    "set_cache",
]


def __getattr__(name: str) -> Any:
    if name in {"LinkedInClient", "RateLimiter"}:
        from linkedin_mcp.services import linkedin

        return getattr(linkedin, name)
    if name in {"CacheService", "cached", "get_cache", "set_cache"}:
        from linkedin_mcp.services import cache

        return getattr(cache, name)
    raise AttributeError(name)
