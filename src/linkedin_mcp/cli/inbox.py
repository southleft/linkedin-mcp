"""Run the MCP inbox as a one-shot check or a foreground watcher."""

import argparse
import asyncio
import json
import sys
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from linkedin_mcp.config.settings import get_settings
from linkedin_mcp.core.lifespan import lifespan
from linkedin_mcp.server import mcp
from linkedin_mcp.services.browser_inbox import BrowserComment, BrowserPreview
from linkedin_mcp.services.inbox import scan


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
    parser.add_argument(
        "--posts", type=int, default=3, help="Recent authored posts to check (0–10)."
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
    if not 0 <= args.posts <= 10 or not 1 <= args.limit <= 100:
        parser.error("Use --posts 0–10 and --limit 1–100.")
    if args.comments_only and not args.posts and not args.observations:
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
        # Reading a comments-only sample should not accidentally check a private mailbox.
        params["conversation_limit"] = 0
        params.update(data)
    return params


async def run(args: argparse.Namespace, params: dict[str, Any]) -> int:
    """Use the same lifespan, inbox service and receipts as an MCP host."""
    settings = get_settings()
    settings.features.browser_fallback = False  # No general-purpose profile automation here.
    settings.linkedin.api_enabled = False  # No legacy login during a poll.
    settings.scheduler.enabled = False
    settings.logging.level = "ERROR"
    async with lifespan(mcp) as ctx:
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
