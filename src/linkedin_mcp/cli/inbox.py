"""Run the MCP inbox as a one-shot check or a foreground watcher."""

import argparse
import asyncio
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from linkedin_mcp.config.settings import Settings, get_settings
from linkedin_mcp.core.context import AppContext
from linkedin_mcp.core.lifespan import init_database, lifespan
from linkedin_mcp.core.logging import configure_logging
from linkedin_mcp.server import mcp
from linkedin_mcp.services.browser_inbox import BrowserComment, BrowserPreview
from linkedin_mcp.services.inbox import scan
from linkedin_mcp.services.linkedin.post_comments import valid_post_urn


class Observations(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: str | None = None
    browser_previews: list[BrowserPreview] | None = Field(None, min_length=1, max_length=100)
    browser_comments: list[BrowserComment] | None = Field(None, min_length=1, max_length=100)


def _options() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="linkedin-mcp-inbox",
        description="Check recent LinkedIn activity. No sends or LinkedIn read receipts.",
    )
    parser.add_argument("--view", choices=["open", "all", "new"], default="open")
    parser.add_argument("--preview", action="store_true", help="Do not register items as observed.")
    parser.add_argument("--details", action="store_true", help="Print content and names in JSON.")
    posts = parser.add_mutually_exclusive_group()
    posts.add_argument(
        "--posts",
        type=int,
        help="Recent authored posts (0–10, default 3 or 0 with --observations).",
    )
    posts.add_argument(
        "--post-urn",
        dest="post_urns",
        action="append",
        metavar="URN",
        help="Check a known post without discovery. Repeat for up to ten URNs.",
    )
    parser.add_argument("--limit", type=int, default=20, help="Items per check (1–100).")
    parser.add_argument("--comments-only", action="store_true", help="Skip messaging.")
    parser.add_argument(
        "--observations",
        action="store_true",
        help="Read a JSON object with browser_previews and/or browser_comments from stdin.",
    )
    parser.add_argument(
        "--watch-minutes",
        type=int,
        metavar="N",
        help="Repeat every N minutes until Ctrl+C. Uses the new view and records observations.",
    )
    args = parser.parse_args()
    if args.post_urns and (
        len(args.post_urns) > 10 or not all(map(valid_post_urn, args.post_urns))
    ):
        parser.error("Use 1–10 valid post URNs.")
    if args.posts is None:
        args.posts = 0 if args.observations or args.post_urns else 3
    if not 0 <= args.posts <= 10 or not 1 <= args.limit <= 100:
        parser.error("Use --posts 0–10 and --limit 1–100.")
    if args.comments_only and not (args.posts or args.post_urns or args.observations):
        parser.error("Select at least one channel.")
    if args.watch_minutes is not None:
        if args.watch_minutes < 1 or args.observations or args.preview or args.view == "all":
            parser.error("Watching requires a positive interval, live sources and tracking.")
        args.view = "new"
    return args


def _arguments(args: argparse.Namespace) -> dict[str, Any]:
    params: dict[str, Any] = {
        "conversation_limit": 0 if args.comments_only else 20,
        "post_limit": args.posts,
        "post_urns": args.post_urns,
        "limit": args.limit,
        "view": args.view,
        "record": not args.preview,
    }
    if args.observations:
        data = Observations.model_validate(json.load(sys.stdin))
        if not (data.browser_previews or data.browser_comments) or (
            args.comments_only and data.browser_previews
        ):
            raise ValueError("Expected a browser sample")
        if data.browser_comments and (args.posts or args.post_urns):
            raise ValueError("Choose supplied comments or live posts.")
        # Reading a comments-only sample should not accidentally check a private mailbox.
        params["conversation_limit"] = 0
        params.update(data)
    return params


@asynccontextmanager
async def _context(settings: Settings, observations_only: bool) -> AsyncIterator[AppContext]:
    """Supplied samples do not require a keychain, provider, or browser."""
    if not observations_only:
        async with lifespan(mcp) as ctx:
            yield ctx
        return
    settings.database.echo = False
    configure_logging(settings.logging)
    engine = await init_database(settings)
    try:
        yield AppContext(settings=settings, db_engine=engine)
    finally:
        if engine is not None:
            await engine.dispose()


async def run(args: argparse.Namespace, params: dict[str, Any]) -> int:
    """Use the same lifespan, inbox service and receipts as an MCP host."""
    settings = get_settings()
    settings.features.browser_fallback = False  # No general-purpose profile automation here.
    settings.linkedin.api_enabled = False  # No legacy login during a poll.
    settings.scheduler.enabled = False
    settings.logging.level = "ERROR"
    observations_only = args.observations and not (args.posts or args.post_urns)
    async with _context(settings, observations_only) as ctx:
        while True:
            result = await scan(ctx, **params)
            if not args.details:
                result.pop("items", None)
            print(json.dumps(result, ensure_ascii=False), flush=True)
            if args.watch_minutes is None or not result["success"]:
                return 0 if result["success"] else 1
            if result["warnings"]:
                # Avoid repeat alerts when observations cannot be persisted.
                return 1
            await asyncio.sleep(args.watch_minutes * 60)


def main() -> int:
    args = _options()
    try:
        params = _arguments(args)
        return asyncio.run(run(args, params))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        # Input validation and upstream errors can contain private inbox text.
        print(
            f"Inbox check failed ({type(exc).__name__}). Check input and configuration.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
