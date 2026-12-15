"""Bounded, read-only post discovery and comment snapshots for the inbox."""

import asyncio
import hashlib
import re
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

from linkedin_mcp.core.exceptions import LinkedInAPIError
from linkedin_mcp.services.linkedin import comment_api
from linkedin_mcp.services.linkedin.analytics_client import LinkedInAnalyticsClient
from linkedin_mcp.services.linkedin.post_data import ProviderPage, social_count
from linkedin_mcp.services.linkedin.posts_client import LinkedInPostsClient

if TYPE_CHECKING:
    from linkedin_mcp.core.context import AppContext

_POST_URN = re.compile(r"urn:li:(activity|ugcPost|share):[0-9]+")
_PERSON = "urn:li:person:"
_MAX_REPLY_THREADS = 3


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    for _ in range(2):
        if isinstance(value, dict):
            value = value.get("text")
    return value if isinstance(value, str) else ""


def _linkedin_path(value: str) -> str:
    try:
        url = urlsplit(value)
        if url.scheme in {"http", "https"} and url.hostname in {"www.linkedin.com", "linkedin.com"}:
            return unquote(url.path.strip("/"))
    except ValueError:
        pass
    return ""


def valid_post_urn(value: str) -> bool:
    return _POST_URN.fullmatch(value) is not None


def profile_slug(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    if "://" in value:
        value = _linkedin_path(value)
        if not value.startswith("in/"):
            return None
        value = value[3:]
    return value.casefold() if re.fullmatch(r"[\w-]+", value) else None


def _timestamp(row: dict[str, Any]) -> int | None:
    """Accept epoch seconds/milliseconds and zoned ISO dates, never relative labels."""
    for key in (
        "created_at",
        "createdAt",
        "posted_at_timestamp",
        "posted_at",
        "postedAt",
        "created",
        "time",
    ):
        value = row.get(key)
        if isinstance(value, dict):
            value = value.get("time")
        numeric = value if isinstance(value, float) else social_count(value)
        if numeric is not None and 0 < numeric < 10**13:
            return int(numeric * (1000 if numeric < 10**11 else 1))
        elif isinstance(value, str):
            try:
                stamp = datetime.fromisoformat(value)
                if stamp.tzinfo:
                    return int(stamp.timestamp() * 1000)
            except (ValueError, OverflowError, OSError):
                pass
    return None


def _provider_warnings(result: Any) -> list[str]:
    details = result.details if isinstance(result, LinkedInAPIError) else _dict(result)
    issues = _dict(details.get("provider_issues"))
    hints = {
        401: "HTTP 401. Check the configured RapidAPI key.",
        403: "HTTP 403. Verify the API subscription and endpoint access.",
        404: "HTTP 404. Verify the endpoint and profile or post identifier.",
        429: "HTTP 429. Wait before retrying and check your API quota.",
        "paused": "Paused after repeated failures. Retry in five minutes.",
        "activity_required": "Use the post’s activity URN for this provider.",
    }
    warnings = []
    for key, name in (("pnd", "PND"), ("fresh_data", "Fresh Data")):
        if key in issues:
            hint = hints.get(
                issues[key], "Check access, network connectivity and the response format."
            )
            warnings.append(f"{name} unavailable. {hint}")
    return warnings


def _failure(key: str, message: str, warnings: list[str]) -> dict[str, Any]:
    return {
        "success": False,
        "error": message,
        key: [],
        "count": 0,
        "source": None,
        "truncated": False,
        "warnings": warnings,
    }


def _page(result: Any, key: str) -> list[Any]:
    """Unwrap the provider envelope, preserving a confirmed empty collection."""
    if isinstance(result, dict):
        if result.get("error") or result.get("success") is False:
            raise ValueError("Provider denied access")
        result = result.get(key, result.get("data", result.get("elements")))
        if isinstance(result, dict):
            result = result.get("elements")
    if not isinstance(result, list):
        raise ValueError("Missing result list")
    return result


def _format_post(row: dict[str, Any]) -> dict[str, Any] | None:
    urn = row.get("urn") or row.get("entityUrn") or row.get("id")
    if not _POST_URN.fullmatch(str(urn)):
        path = _linkedin_path(_text(row.get("post_url")))
        if match := _POST_URN.fullmatch(path.removeprefix("feed/update/")):
            urn = match.group()
        elif match := re.fullmatch(r"posts/.+[-_]activity-([0-9]+)(?:-[^/]*)?", path):
            urn = f"urn:li:activity:{match[1]}"
        elif match := re.fullmatch(
            r"urn:li:fsd_update:\((urn:li:activity:[0-9]+),[^)]*\)", str(urn)
        ):
            urn = match[1]
        else:
            return None
    social = _dict(_dict(row.get("socialDetail")).get("totalSocialActivityCounts"))
    engagement = _dict(row.get("engagement"))
    return {
        "urn": urn,
        "text": _text(row.get("commentary") or row.get("text"))[:500],
        "created_at": _timestamp(row),
        "comments": social_count(
            engagement.get("comments", row.get("numComments", social.get("numComments")))
        ),
        "reactions": social_count(
            engagement.get("likes", row.get("numLikes", social.get("numLikes")))
        ),
        "has_media": bool(
            row.get("content")
            or row.get("image")
            or row.get("video")
            or any(_dict(row.get("media")).values())
        ),
    }


async def read_my_posts(
    ctx: "AppContext",
    count: int = 10,
    profile_id: str | None = None,
    *,
    fallback_profile_id: str | None = None,
) -> dict[str, Any]:
    """Discover recent posts for an explicit public profile or the signed-in member."""
    warnings: list[str] = []
    if not 1 <= count <= 100:
        return _failure("posts", "count must be between 1 and 100.", warnings)

    official = ctx.official_client
    provider = ctx.data_provider or ctx.linkedin_client
    rows = None
    source = "official_api"
    # An explicit public ID selects that profile. Never silently substitute a
    # different signed-in account when that profile is unavailable.
    if not profile_id and official and official.is_authenticated and official._access_token:
        if "r_member_social" not in official.scopes:
            warnings.append("Discovery requires r_member_social. Use post_urns to check known posts.")
        else:
            try:
                member = _dict(await asyncio.to_thread(official.get_my_profile))
                profile_id = profile_slug(member.get("public_id") or member.get("publicIdentifier"))
                if member.get("id"):
                    member_urn = _PERSON + str(member["id"])
                    api = LinkedInAnalyticsClient(official._access_token, member_urn)
                    rows = _page(await asyncio.to_thread(api.get_my_posts, count=count), "posts")
                    profile_id = member_urn
            except Exception:
                warnings.append("Official post discovery unavailable. Check r_member_social access.")

    if rows is None and provider:
        try:
            profile_id = profile_id or profile_slug(fallback_profile_id)
            if not profile_id:
                own = await provider.get_own_profile()
                own = _dict(own.get("data", own))
                profile_id = (
                    own.get("public_id")
                    or own.get("publicIdentifier")
                    or _dict(own.get("miniProfile")).get("publicIdentifier")
                )
            profile_id = profile_slug(profile_id)
            if profile_id:
                result = await provider.get_profile_posts(profile_id, limit=count)
                source = _dict(result).get("source", "linkedin_client")
                rows = _page(result, "posts")
                warnings.extend(_provider_warnings(result))
        except Exception as exc:
            warnings.extend(
                _provider_warnings(exc)
                or ["The configured provider could not read this profile's posts."]
            )

    if rows is None:
        return _failure(
            "posts",
            "Could not discover posts. Supply post URNs or configure a public profile ID and post provider.",
            warnings,
        )
    posts = {}
    if isinstance(rows, ProviderPage) and rows.skipped_reposts:
        warnings.append("Skipped a repost or a post attributed to another author.")
    for row in rows:
        author = _dict(_dict(row).get("author"))
        username = profile_slug(author.get("publicIdentifier") or author.get("profile_url"))
        if (
            _dict(row).get("reposted")
            or _dict(row).get("resharedPost")
            or _dict(row).get("reshareContext")
            or (username and profile_slug(profile_id) and username != profile_slug(profile_id))
        ):
            warnings.append("Skipped a repost or a post attributed to another author.")
            continue
        if post := _format_post(_dict(row)):
            if username and username == profile_slug(profile_id) and author.get("id"):
                post["author_id"] = str(author["id"])
            posts[post["urn"]] = post
        else:
            warnings.append("Skipped a post with no recognizable LinkedIn post URN.")
    if rows and not posts:
        return _failure("posts", "No usable post URNs were returned.", warnings)
    return {
        "success": True,
        "profile_id": profile_id,
        "posts": list(posts.values())[:count],
        "source": source,
        "count": min(len(posts), count),
        "truncated": len(rows) >= count
        or len(posts) < len(rows)
        or (isinstance(rows, ProviderPage) and rows.truncated),
        "warnings": list(dict.fromkeys(warnings)),
    }


def _comment(
    row: dict[str, Any],
    profile_id: str | None,
    profile_member_id: str | None,
    parent: str | None = None,
) -> dict[str, Any] | None:
    author = _dict(row.get("author") or row.get("commenter") or row.get("commenterActor"))
    actor_urn = _text(row.get("actor_urn") or author.get("urn") or author.get("entityUrn")) or None
    name = _text(row.get("actor_name") or author.get("name") or row.get("commenter_name"))
    public_id = profile_slug(
        row.get("actor_public_id")
        or author.get("publicIdentifier")
        or author.get("profile_url")
        or author.get("navigationUrl")
        or row.get("commenter_linkedin_url")
    )
    is_self = None
    if (
        profile_id
        and profile_id.startswith(_PERSON)
        and actor_urn
        and actor_urn.startswith(_PERSON)
    ):
        is_self = actor_urn == profile_id
    elif profile_member_id and author.get("id"):
        is_self = str(author["id"]) == str(profile_member_id)
    elif public_id and profile_slug(profile_id) and not public_id.startswith("acoa"):
        is_self = public_id == profile_slug(profile_id)

    urn = _text(row.get("urn") or row.get("commentUrn") or row.get("entityUrn"))
    comment_id = row.get("id") or row.get("comment_id") or urn
    text = _text(
        row.get("text") or row.get("comment") or row.get("commentary") or row.get("message")
    )
    created_at = _timestamp(row)
    parent = (
        row.get("parent_comment")
        or row.get("parentComment")
        or row.get("parent_comment_id")
        or parent
    )
    if not comment_id or not isinstance(comment_id, (str, int)) or isinstance(comment_id, bool):
        if not text or not (actor_urn or public_id or name):
            return None
        # Some providers omit the ID. This fingerprint is for deduplication
        # only and must never be used as a reply target.
        fields = [actor_urn or public_id or name, created_at, parent, text]
        comment_id = "fingerprint:" + hashlib.sha256(repr(fields).encode()).hexdigest()
    elif match := re.fullmatch(
        r"urn:li:comment:\(urn:li:activity:[0-9]+,([0-9]+)\)", str(comment_id)
    ):
        urn = str(comment_id)
        comment_id = match[1]
    return {
        "id": str(comment_id),
        "urn": urn or None,
        "actor_urn": actor_urn,
        "actor_name": name or None,
        "actor_public_id": public_id,
        "is_self": is_self,
        "text": text,
        "parent_comment": str(parent) if isinstance(parent, (str, int)) else None,
        "reply_count": social_count(row.get("reply_count")),
        "created_at": created_at,
        "author": author,
        "engagement": _dict(row.get("engagement")),
    }


async def _official_comments(
    api: LinkedInPostsClient, urn: str, limit: int
) -> tuple[list[Any], bool, bool]:
    result = await asyncio.to_thread(api.get_post_comments, urn, count=limit)
    rows = _page(result, "comments")
    # LinkedIn often omits commentsSummary. Check reported threads first, then
    # use any remaining budget to look for replies with an unknown count.
    partial_threads = False
    checked: set[str] = set()
    for row in sorted(rows, key=lambda r: r.get("reply_count") is None):
        parent = row.get("urn")
        if row.get("reply_count") == 0 or parent in checked:
            continue
        if (
            not parent
            or not comment_api.COMMENT.fullmatch(parent)
            or len(checked) >= _MAX_REPLY_THREADS
        ):
            partial_threads = True
            continue
        checked.add(parent)
        try:
            page = await asyncio.to_thread(api.get_post_comments, parent, count=limit)
            row["replies"] = _page(page, "comments")
            partial_threads |= bool(page.get("truncated"))
        except Exception:
            partial_threads = True
    return rows, bool(result.get("truncated")), partial_threads


async def read_post_comments(
    ctx: "AppContext",
    post_urn: str,
    limit: int = 50,
    profile_id: str | None = None,
    *,
    profile_member_id: str | None = None,
) -> dict[str, Any]:
    """Read one comment window. Include inline replies and bounded official reply threads."""
    warnings: list[str] = []
    if not valid_post_urn(post_urn) or not 1 <= limit <= 100:
        return _failure(
            "comments", "Use an activity, share or ugcPost URN and limit 1–100.", warnings
        )
    official = ctx.official_client
    provider = ctx.data_provider or ctx.linkedin_client
    rows = None
    truncated = False
    source = "official_api"
    if (
        official
        and official.is_authenticated
        and official._access_token
        and not post_urn.startswith("urn:li:activity:")
    ):
        if "r_member_social_feed" not in official.scopes:
            warnings.append(comment_api.READ_HINT)
        else:
            try:
                api = LinkedInPostsClient(official._access_token)
                rows, truncated, partial_threads = await _official_comments(api, post_urn, limit)
                if partial_threads:
                    truncated = True
                    warnings.append(
                        "Reply coverage is partial. Use get_comment_replies with a full comment URN to check a thread."
                    )
            except Exception:
                warnings.append(
                    "Official comments unavailable. Check the post URN and read access."
                )
        if rows and not (profile_id or "").startswith(_PERSON):
            try:
                member = _dict(await asyncio.to_thread(official.get_my_profile))
                if member.get("id"):
                    profile_id = _PERSON + str(member["id"])
            except Exception:
                warnings.append("Could not identify your own comments.")

    if rows is None and provider:
        try:
            result = await provider.get_post_comments(post_urn, limit=limit)
            source = _dict(result).get("source", "linkedin_client")
            rows = _page(result, "comments")
            warnings.extend(_provider_warnings(result))
        except Exception as exc:
            warnings.extend(
                _provider_warnings(exc)
                or ["The configured provider could not read these comments."]
            )

    if rows is None:
        return _failure(
            "comments",
            "Comments unavailable. Check provider access or use a share or ugcPost URN with official read access.",
            warnings,
        )

    comments = {}
    if isinstance(rows, ProviderPage) and rows.truncated:
        truncated = True
    missing_replies = False
    for row in rows:
        item = _comment(_dict(row), profile_id, profile_member_id)
        if not item:
            warnings.append("Skipped a comment without a usable ID or author and text.")
            truncated = True
            continue
        comments[item["id"]] = item
        replies = row.get("replies")
        replies = replies if isinstance(replies, list) else []
        expected = (
            row.get("reply_count") or item["engagement"].get("replies") or row.get("num_replies")
        )
        if (social_count(expected) or 0) > len(replies):
            missing_replies = True
        for reply in replies:
            child = _comment(_dict(reply), profile_id, profile_member_id, item["urn"] or item["id"])
            if child:
                comments[child["id"]] = child
            else:
                missing_replies = True
    if rows and not comments:
        return _failure("comments", "No usable comments were returned.", warnings)
    if missing_replies:
        warnings.append("Some reported replies were not returned.")
    if any(key.startswith("fingerprint:") for key in comments):
        warnings.append(
            "Some IDs are local fingerprints. Identical comments can merge and edits can reappear."
        )
    if any(item["created_at"] is None for item in comments.values()):
        warnings.append("Some comments have no absolute timestamp. Their order may be approximate.")
    if source in {"linkedin_client", "linkedin_api"}:
        warnings.append(
            "The unofficial client orders comments by relevance and may miss recent comments."
        )
    items = sorted(comments.values(), key=lambda row: row["created_at"] or 0, reverse=True)[:limit]
    return {
        "success": True,
        "source": source,
        "comments": items,
        "count": len(items),
        "truncated": truncated
        or missing_replies
        or (source != "official_api" and len(rows) >= limit)
        or len(comments) > limit,
        "warnings": list(dict.fromkeys(warnings)),
    }
