"""Shared shapes for public post and comment data from both RapidAPI clients."""

import re
from typing import Any
from urllib.parse import parse_qs, urlsplit


class ProviderPage(list[dict[str, Any]]):
    """Preserve the list interface along with declared gaps in coverage."""

    truncated: bool = False
    skipped_reposts: bool = False


class ProviderReadError(RuntimeError):
    """Pass only the HTTP status to the fallback chain, never the response body."""

    def __init__(self, status: int):
        super().__init__("Public data provider request failed")
        self.status = status


def social_count(value: Any) -> int | None:
    """Missing and approximate counts are unknown, not confirmed zeroes."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 15:
        return int(value)
    return None


def provider_rows(data: Any) -> list[dict[str, Any]]:
    """Only a well-formed, successful list response can establish an empty page."""
    if (
        not isinstance(data, dict)
        or data.get("error")
        or data.get("success") is False
        or not isinstance(data.get("data"), list)
    ):
        raise ValueError("Invalid post or comment response")
    rows: list[dict[str, Any]] = data["data"]
    return rows


def _author(data: dict[str, Any], role: str) -> dict[str, Any]:
    author = data.get("author")
    author = author if isinstance(author, dict) else {}
    full_name = " ".join(
        str(author.get(field) or "") for field in ("firstName", "lastName")
    ).strip()
    return {
        "id": author.get("id"),
        "name": data.get(f"{role}_name")
        or data.get("author_name")
        or author.get("name")
        or full_name
        or None,
        "headline": data.get(f"{role}_headline")
        or data.get("author_headline")
        or author.get("headline")
        or author.get("title"),
        "profile_url": data.get(f"{role}_linkedin_url")
        or data.get("author_url")
        or author.get("profile_url")
        or author.get("linkedinUrl")
        or author.get("url"),
        "profile_image": data.get(f"{role}_image_url")
        or data.get("author_image")
        or author.get("profile_image"),
        "publicIdentifier": author.get("publicIdentifier")
        or author.get("username")
        or data.get(f"{role}_public_id"),
    }


def _posted_at(data: dict[str, Any]) -> Any:
    return (
        data.get("postedDateTimestamp")
        or data.get("createdAt")
        or data.get("posted_at_timestamp")
        or data.get("created_at")
        or data.get("posted_at")
        or data.get("time")
    )


def _social_counts(data: dict[str, Any]) -> dict[str, Any]:
    counts = data.get("totalSocialActivityCounts")
    return counts if isinstance(counts, dict) else {}


def provider_post(data: dict[str, Any], source: str) -> dict[str, Any]:
    text = data.get("text") or data.get("commentary") or ""
    counts = _social_counts(data)
    engagement = {
        "likes": social_count(
            data.get("totalReactionCount", counts.get("totalReactionCount", data.get("num_likes")))
        ),
        "comments": social_count(
            data.get("commentsCount", counts.get("numComments", data.get("num_comments")))
        ),
        "reposts": social_count(data.get("repostsCount", data.get("num_reposts"))),
    }
    return {
        "urn": data.get("urn") or data.get("post_urn") or data.get("id"),
        "text": text,
        "commentary": text,
        "post_url": data.get("postUrl") or data.get("post_url") or data.get("url"),
        "reposted": bool(data.get("reposted") or data.get("resharedPost")),
        "author": _author(data, "poster"),
        "engagement": engagement,
        # Existing analytics consumers expect flat numeric fields.
        "numLikes": engagement["likes"] or 0,
        "numComments": engagement["comments"] or 0,
        "numReposts": engagement["reposts"] or 0,
        "article": data.get("article"),
        "poll": data.get("poll"),
        "media": {
            "images": data.get("images", []),
            "video": data.get("video"),
            "document": data.get("document"),
        },
        "posted_at": _posted_at(data),
        "source": source,
    }


def _permalink_ids(value: Any) -> tuple[str | None, str | None, str | None]:
    """Extract a canonical parent and comment from a PND LinkedIn permalink."""
    try:
        url = urlsplit(value if isinstance(value, str) else "")
        if url.hostname not in {"www.linkedin.com", "linkedin.com"}:
            return None, None, None
        fields = parse_qs(url.query, max_num_fields=32)
    except ValueError:
        return None, None, None
    pattern = re.compile(r"urn:li:comment:\((?:urn:li:)?activity:([0-9]+),([0-9]+)\)")
    parent = pattern.fullmatch(fields.get("commentUrn", [""])[0])
    child = pattern.fullmatch(fields.get("replyUrn", [""])[0])
    if not parent or ("replyUrn" in fields and not child) or (child and parent[1] != child[1]):
        return None, None, None
    comment = child or parent
    urn = f"urn:li:comment:(urn:li:activity:{comment[1]},{comment[2]})"
    parent_urn = f"urn:li:comment:(urn:li:activity:{parent[1]},{parent[2]})" if child else None
    return comment[2], urn, parent_urn


def provider_comment(data: dict[str, Any], source: str, *, nested: bool = False) -> dict[str, Any]:
    comment_id, urn, parent = _permalink_ids(data.get("permalink"))
    counts = _social_counts(data)
    replies = data.get("replies")
    replies = replies if isinstance(replies, list) and not nested else []
    return {
        "id": comment_id or data.get("comment_id") or data.get("id"),
        "urn": urn or data.get("comment_urn") or data.get("commentUrn") or data.get("urn"),
        "actor_urn": data.get("actor_urn") or data.get("commenter_urn"),
        "parent_comment": parent
        or data.get("parent_comment")
        or data.get("parentComment")
        or data.get("parent_comment_id"),
        "replies": [
            provider_comment(reply, source, nested=True)
            for reply in replies
            if isinstance(reply, dict)
        ],
        "text": data.get("text") or data.get("comment"),
        "author": _author(data, "commenter"),
        "engagement": {
            "likes": social_count(counts.get("totalReactionCount", data.get("num_likes"))) or 0,
            "replies": social_count(counts.get("numComments", data.get("num_replies"))) or 0,
        },
        "posted_at": _posted_at(data),
        "source": source,
    }
