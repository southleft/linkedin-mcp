"""Poll recent activity without sending, marking seen or retaining message bodies."""

import hashlib
import json
from collections import Counter
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import Column, MetaData, String, Table, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from linkedin_mcp.core.context import AppContext
from linkedin_mcp.core.exceptions import LinkedInAuthError, LinkedInRateLimitError
from linkedin_mcp.services.browser_inbox import BrowserComment, BrowserPreview
from linkedin_mcp.services.linkedin.post_comments import (
    profile_slug,
    read_my_posts,
    read_post_comments,
    valid_post_urn,
)
from linkedin_mcp.services.triage import triage

Item = dict[str, Any]
View = Literal["open", "new", "all"]
Status = Literal["open", "done", "dismissed"]

# No message text, names, public identifiers, or LinkedIn URLs in the database.
_receipts = Table(
    "inbox_receipts",
    MetaData(),
    Column("item_id", String(32), primary_key=True),
    Column("status", String(12), nullable=False),
)


def _key(*values: Any) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()[:32]


def _iso(stamp: int | None) -> str | None:
    if stamp and 0 < stamp < 10**13:
        return datetime.fromtimestamp(stamp / 1000, UTC).isoformat()
    return None


def messaging_error(exc: Exception) -> Item:
    """Keep login challenges, provider changes, and rate limits distinct and private."""
    if isinstance(exc, LinkedInAuthError):
        message = (
            "Cannot verify your LinkedIn session. Run linkedin-mcp-auth browser for direct reads "
            "or supply visible previews from authorized Chrome with browser_previews."
        )
    elif isinstance(exc, LinkedInRateLimitError):
        message = "Messaging rate limit reached. Wait before checking again."
    elif isinstance(exc, ValueError) and str(exc) in {
        "limit must be between 1 and 100",
        "count must be between 1 and 100",
        "before_timestamp must be a positive timestamp in milliseconds",
        "Use a conversation URN from get_conversations",
        "Conversation belongs to a different mailbox",
        "Messaging is disabled by FEATURE_MESSAGING_ENABLED",
    }:
        message = str(exc)
    elif "Executable doesn't exist" in str(exc):
        message = "Browser missing. Run playwright install chromium."
    else:
        message = "Messaging unavailable. Check network access, browser installation and the LinkedIn response format."
    return {"success": False, "error": message}


def _dm(thread: Item) -> Item | None:
    message = thread.get("last_message") or {}
    direction = message.get("direction", "unknown")
    if direction == "outbound":
        return None
    body = message.get("body") or thread.get("last_message_preview") or ""
    timestamp = message.get("delivered_at") or thread.get("last_activity_at")
    message_id = message.get("message_id")
    fingerprint = message_id or [timestamp, message.get("sender_profile_urn"), body]
    group = thread.get("is_group_chat")
    return {
        "item_id": _key("dm", thread["mailbox_urn"], thread["conversation_id"], fingerprint),
        "channel": "dm",
        "conversation_id": thread["conversation_id"],
        "message_id": message_id or None,
        "author": message.get("sender_name") or None,
        "thread": thread.get("title"),
        "thread_url": thread.get("thread_url"),
        "group": group,
        "unread_count": thread.get("unread_count"),
        "direction": direction,
        "received_at": _iso(timestamp),
        "text": body[:1000],
        "text_truncated": len(body) > 1000,
        **triage(body, direction=direction, public=False, group=group is not False),
    }


def pending_comments(
    post: Item, rows: list[Item], *, source: str | None = None
) -> list[Item]:
    """Suppress the user's own comments and parents with a visible direct self-reply."""
    answered = {
        str(c["parent_comment"]) for c in rows if c.get("is_self") and c.get("parent_comment")
    }
    items = []
    for comment in rows:
        if comment["is_self"] or {comment["id"], str(comment.get("urn"))} & answered:
            continue
        direction = "inbound" if comment["is_self"] is False else "unknown"
        body = comment["text"]
        items.append(
            {
                "item_id": _key("comment", post["urn"], comment["id"]),
                "channel": "comment",
                "source": source,
                "post_urn": post["urn"],
                "post_excerpt": post.get("text", "")[:220],
                "comment_id": comment["id"],
                "comment_urn": comment.get("urn"),
                "parent_comment": comment.get("parent_comment"),
                "author": comment.get("actor_name"),
                "actor_public_id": comment.get("actor_public_id"),
                "actor_urn": comment.get("actor_urn"),
                "direction": direction,
                "received_at": _iso(comment["created_at"]),
                "text": body[:1000],
                "text_truncated": len(body) > 1000,
                **triage(
                    body, direction=direction, public=True,
                    profile_management=source == "official_api",
                ),
            }
        )
    return items


async def _messages(ctx: AppContext, limit: int) -> tuple[Item, list[Item], str | None]:
    """The inbox is thread-oriented. Consult the thread for context before drafting."""
    try:
        async with ctx.messaging() as client:
            threads = await client.get_conversations(limit=limit)
            profile = client.mailbox_public_id
        items = [item for thread in threads if (item := _dm(thread))]
        return (
            {
                "success": True,
                "source": "browser",
                "count": len(threads),
                "limit_reached": len(threads) >= limit,
                "outbound_excluded": len(threads) - len(items),
                "scope": "Most recent message per conversation on the first available inbox page.",
            },
            items,
            profile,
        )
    except Exception as exc:
        return messaging_error(exc), [], None


def _coverage(page: Item) -> Item:
    return {
        key: page[key]
        for key in ("success", "count", "source", "truncated", "warnings", "error")
        if key in page
    }


async def _posts(
    ctx: AppContext,
    profile_id: str | None,
    post_urns: list[str] | None,
    post_limit: int,
    comments_per_post: int,
    fallback_profile_id: str | None,
) -> tuple[Item, list[Item]]:
    coverage: Item = {}
    if post_urns:
        profile_id = profile_id or fallback_profile_id
        posts = [{"urn": urn} for urn in dict.fromkeys(post_urns)]
    else:
        try:
            page = await read_my_posts(
                ctx,
                count=post_limit,
                profile_id=profile_id,
                fallback_profile_id=fallback_profile_id,
            )
        except Exception:
            page = {"success": False, "error": "Post discovery failed."}
        coverage["posts"] = _coverage(page)
        if not page["success"]:
            return coverage, []
        profile_id = page.get("profile_id")
        posts = page["posts"]

    items = []
    for post in posts:
        urn = post["urn"]
        try:
            result = await read_post_comments(
                ctx,
                urn,
                limit=comments_per_post,
                profile_id=profile_id,
                profile_member_id=post.get("author_id"),
            )
            coverage[urn] = _coverage(result)
            if result["success"]:
                pending = pending_comments(post, result["comments"], source=result.get("source"))
                coverage[urn]["own_or_answered_excluded"] = result["count"] - len(pending)
                items.extend(pending)
                if post.get("comments") and int(post["comments"]) > result["count"]:
                    coverage[urn]["truncated"] = True
                    coverage[urn].setdefault("warnings", []).append(
                        "The post reports more comments than were returned."
                    )
        except Exception:
            coverage[urn] = {"success": False, "error": "Comment lookup failed for this post."}
    return coverage, items


async def _states(engine: AsyncEngine, ids: list[str]) -> dict[str, str]:
    states = {}
    async with engine.begin() as conn:
        await conn.run_sync(_receipts.metadata.create_all)
        for start in range(0, len(ids), 500):
            result = await conn.execute(
                select(_receipts).where(_receipts.c.item_id.in_(ids[start : start + 500]))
            )
            states.update({row.item_id: row.status for row in result})
    return states


async def set_status(ctx: AppContext, item_ids: list[str], status: Status) -> Item:
    """Only change receipts actually issued to the caller. Reject mixed stale batches."""
    if not ctx.db_engine:
        return {"success": False, "error": "Inbox storage unavailable."}
    if not 1 <= len(item_ids) <= 100 or status not in ("open", "done", "dismissed"):
        return {"success": False, "error": "Supply 1–100 IDs and open, done or dismissed."}
    try:
        async with ctx.inbox_lock:
            existing = await _states(ctx.db_engine, item_ids)
            if set(existing) != set(item_ids):
                return {"success": False, "error": "Unknown item ID. No items changed."}
            async with ctx.db_engine.begin() as conn:
                await conn.execute(
                    update(_receipts).where(_receipts.c.item_id.in_(item_ids)).values(status=status)
                )
    except Exception:
        return {"success": False, "error": "Could not save inbox status."}
    return {"success": True, "count": len(existing), "status": status}


def _observations(
    channel: str, owner: str, rows: list[BrowserPreview] | list[BrowserComment]
) -> tuple[Item, list[Item]]:
    """No stable upstream IDs are assumed for previews. Relative times change between checks."""
    items = []
    for row in rows:
        if isinstance(row, BrowserPreview):
            if row.direction == "outbound":
                continue
            direction = row.direction
            key = _key("preview", owner, row.thread, row.text)
            details: Item = {"thread": row.thread, "group": row.group}
        else:
            if row.is_self or row.answered_by_me:
                continue
            direction = "inbound" if row.is_self is False else "unknown"
            key = _key("visible_comment", owner, row.post_urn, row.author, row.text)
            details = {"author": row.author, "post_urn": row.post_urn}
        items.append(
            {
                **details,
                "item_id": key,
                "channel": channel,
                "source": "browser_observation",
                "direction": direction,
                "displayed_time": row.displayed_time,
                "received_at": None,
                "text": row.text[:1000],
                "text_truncated": len(row.text) > 1000,
                **triage(
                    row.text,
                    direction=direction,
                    public=channel == "comment",
                    group=isinstance(row, BrowserPreview) and row.group is not False,
                ),
            }
        )
    return {
        "success": True,
        "source": "browser_observation",
        "count": len(rows),
        "excluded": len(rows) - len(items),
        "truncated": True,
        "warnings": [
            "Visible sample only. Verify identity and context in Chrome before drafting. "
            "Identical previews may merge, and edits or different sources may appear as new."
        ],
    }, items


async def scan(
    ctx: AppContext,
    *,
    view: View = "open",
    limit: int = 20,
    conversation_limit: int = 20,
    post_limit: int = 3,
    comments_per_post: int = 20,
    post_urns: list[str] | None = None,
    profile_id: str | None = None,
    record: bool = True,
    browser_previews: list[BrowserPreview] | None = None,
    browser_comments: list[BrowserComment] | None = None,
) -> Item:
    """Acknowledge observation only for items actually returned, never an entire time range."""
    if (
        not 1 <= limit <= 100
        or not 0 <= conversation_limit <= 100
        or not 0 <= post_limit <= 10
        or not 1 <= comments_per_post <= 100
        or view not in ("open", "new", "all")
        or (
            post_urns is not None
            and (not 1 <= len(post_urns) <= 10 or not all(map(valid_post_urn, post_urns)))
        )
        or not (
            conversation_limit or post_limit or post_urns or browser_previews or browser_comments
        )
        or (browser_previews is not None and not 1 <= len(browser_previews) <= 100)
        or (browser_comments is not None and (post_urns or not 1 <= len(browser_comments) <= 100))
    ):
        return {
            "success": False,
            "error": "Check limits, post URNs and selected sources. See check_linkedin_inbox.",
        }

    coverage: Item = {}
    candidates = []
    profile_id = profile_id or ctx.settings.linkedin.profile_id
    mailbox_profile = None
    if browser_previews or browser_comments:
        profile_id = profile_slug(profile_id)
    if (browser_previews or browser_comments) and not profile_id:
        return {
            "success": False,
            "error": "Supply your own profile_id to scope Chrome observations.",
        }
    if browser_previews is not None:
        if ctx.settings.features.messaging_enabled:
            coverage["dms"], messages = _observations("dm", profile_id or "", browser_previews)
            candidates.extend(messages)
        else:
            coverage["dms"] = {"success": False, "error": "Messaging is disabled."}
    elif conversation_limit:
        coverage["dms"], messages, mailbox_profile = await _messages(ctx, conversation_limit)
        candidates.extend(messages)
    if browser_comments is not None:
        coverage["comments"], comments = _observations(
            "comment", profile_id or "", browser_comments
        )
        candidates.extend(comments)
    elif post_urns or post_limit:
        checks, comments = await _posts(
            ctx, profile_id, post_urns, post_limit, comments_per_post, mailbox_profile
        )
        coverage.update(checks)
        candidates.extend(comments)

    # A successful post listing alone cannot establish comment coverage.
    sources = [v for k, v in coverage.items() if k != "posts" or not v.get("count")]
    success = any(v["success"] for v in sources)
    partial = any(
        not v["success"] or v.get("truncated") or v.get("limit_reached") for v in coverage.values()
    )
    by_id = {x["item_id"]: x for x in candidates}
    warnings = []
    async with ctx.inbox_lock:
        engine = ctx.db_engine
        states: dict[str, str] = {}
        if engine and by_id:
            try:
                states = await _states(engine, list(by_id))
            except Exception:
                engine = None
        if engine is None:
            warnings.append(
                "Local tracking unavailable. Showing the current window with unknown prior status."
            )
            partial = True
        visible = []
        for key, item in by_id.items():
            item["is_new"] = key not in states if engine else None
            item["status"] = states.get(key, "open") if engine else "unknown"
            if view == "new" and item["is_new"] is False:
                continue
            if view == "open" and item["status"] in {"done", "dismissed"}:
                continue
            visible.append(item)

        visible.sort(key=lambda i: i["received_at"] or "", reverse=True)
        visible.sort(
            key=lambda i: ({"high": 0, "normal": 1, "low": 2}[i["priority"]], not i["is_new"])
        )
        items = visible[:limit]
        new = [{"item_id": i["item_id"], "status": "open"} for i in items if i["is_new"]]
        recorded = 0
        if record and engine and new:
            try:
                async with engine.begin() as conn:
                    await conn.execute(insert(_receipts), new)
                recorded = len(new)
            except Exception:
                partial = True
                warnings.append("Could not record this check. Items may reappear as new.")

    return {
        "success": success,
        "partial": partial,
        **(
            {} if success else {"error": "No selected inbox source could be checked. See coverage."}
        ),
        "checked_at": datetime.now(UTC).isoformat(),
        "coverage": coverage,
        "warnings": warnings,
        "recorded": recorded,
        "summary": {
            "returned": len(items),
            "remaining_in_window": len(visible) - len(items),
            "new_returned": sum(bool(i["is_new"]) for i in items) if engine else None,
            "by_priority": dict(Counter(i["priority"] for i in items)),
            "by_channel": dict(Counter(i["channel"] for i in items)),
            "by_intent": dict(Counter(i["intent"] for i in items)),
        },
        "items": items,
    }
