"""Identifiers, response shapes and permission guidance for LinkedIn's Comments API."""

import re
from typing import Any

from linkedin_mcp.services.linkedin.post_data import social_count

COMMENT = re.compile(r"urn:li:comment:\((urn:li:activity:[0-9]+),([0-9]+)\)")
COMMENT_ID = re.compile(r"[0-9]+")
IMAGE = re.compile(r"urn:li:image:[A-Za-z0-9_-]+")
POST_HINT = "Use the original share or ugcPost URN. An activity ID cannot be substituted."
PARENT_HINT = "Use the full parent urn from get_comments_official, e.g. urn:li:comment:(urn:li:activity:123,456)."
READ_HINT = (
    "Check Community Management API access and restricted r_member_social_feed. "
    "Include --read-comments in your linkedin-mcp-auth oauth command."
)
WRITE_HINT = (
    "Check Community Management API access and w_member_social_feed. "
    "Include --write-comments in your linkedin-mcp-auth oauth command."
)
ID_HINT = "Provide a numeric ID or full comment URN."


def numeric_id(value: str) -> str | None:
    if match := COMMENT.fullmatch(value):
        return match[2]
    return value if COMMENT_ID.fullmatch(value) else None


def write_error(status: int | None = None) -> dict[str, Any]:
    """Never expose response bodies or advise repeating a potentially completed change."""
    result: dict[str, Any] = {"success": False, "delivery": "rejected"}
    if status is not None:
        result["status_code"] = status
    if status is None or not 400 <= status < 500 or status == 408:
        result["delivery"] = "unconfirmed"
        result["error"] = "Comment change unconfirmed. Check LinkedIn before trying again."
    elif status in {401, 403}:
        result["error"] = f"LinkedIn denied the comment change (HTTP {status}). {WRITE_HINT}"
    elif status == 429:
        result["error"] = "LinkedIn rate limited this comment change. Wait before trying again."
    else:
        result["error"] = (
            f"LinkedIn rejected the comment change (HTTP {status}). Check the target and content."
        )
    return result


def comment_identity(
    row: dict[str, Any], header_id: str | None = None
) -> tuple[str | None, str | None]:
    """Return consistent IDs only. Post URNs and activity URNs have different IDs."""
    raw_id = row.get("id")
    urn = row.get("commentUrn") or row.get("$URN")
    if not row.get("commentUrn") and urn and COMMENT_ID.fullmatch(str(urn)):
        raw_id, urn = raw_id or urn, None
    if not urn and isinstance(raw_id, str) and COMMENT.fullmatch(raw_id):
        urn, raw_id = raw_id, None
    match = COMMENT.fullmatch(urn) if isinstance(urn, str) else None
    if urn and not match:
        raise ValueError("Malformed comment URN")
    ids = {str(i) for i in (raw_id, header_id, match[2] if match else None) if i is not None}
    if not ids:
        return None, None
    if len(ids) != 1 or not COMMENT_ID.fullmatch(comment_id := ids.pop()):
        raise ValueError("Invalid or conflicting comment IDs")
    activity = row.get("object")
    if isinstance(activity, str) and re.fullmatch(r"urn:li:activity:[0-9]+", activity):
        if match and match[1] != activity:
            raise ValueError("Conflicting activity URNs")
        urn = f"urn:li:comment:({activity},{comment_id})"
    return comment_id, urn


def check_reply(parent: str, comment_id: str, urn: str | None) -> None:
    """A reply must be distinct from its parent and belong to the same activity."""
    thread = COMMENT.fullmatch(parent)
    reply = COMMENT.fullmatch(urn) if urn else None
    if not thread or thread[2] == comment_id or (reply and reply[1] != thread[1]):
        raise ValueError("Unexpected reply target")


def _comment(row: Any, parent: str | None) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise ValueError("Malformed comment")
    comment_id, urn = comment_identity(row)
    if not comment_id:
        raise ValueError("Missing comment ID")
    reported_parent = row.get("parentComment", parent)
    if reported_parent is not None:
        if not isinstance(reported_parent, str) or (parent and reported_parent != parent):
            raise ValueError("Unexpected parent comment")
        check_reply(reported_parent, comment_id, urn)
    return {
        "id": comment_id,
        "urn": urn,
        "actor_urn": row.get("actor"),
        "actor_name": (row.get("actorInfo") or {}).get("name"),
        "text": (row.get("message") or {}).get("text", ""),
        "parent_comment": reported_parent or parent,
        "created_at": row.get("createdAt") or (row.get("created") or {}).get("time"),
        "content": row.get("content") or [],
        "reply_count": social_count(
            (row.get("commentsSummary") or {}).get("totalFirstLevelComments")
        ),
    }


def comment_page(data: Any, parent: str | None, start: int, count: int) -> dict[str, Any]:
    """Only an actual list establishes an empty page. A full page may have a successor."""
    if (
        not isinstance(data, dict)
        or data.get("error")
        or data.get("success") is False
        or not isinstance(data.get("elements"), list)
    ):
        raise ValueError("Invalid comments response")
    comments = [_comment(row, parent) for row in data["elements"]]
    paging = data.get("paging", {})
    if paging.get("start", start) != start:
        raise ValueError("Unexpected page start")
    total = social_count(paging.get("total"))
    page_size = social_count(paging.get("count")) or count
    end = start + len(comments)
    more = any(link.get("rel") == "next" for link in paging.get("links") or [])
    more |= end < total if total is not None else len(comments) >= page_size
    return {
        "success": True,
        "comments": comments,
        "count": len(comments),
        "paging": {"start": start, "count": page_size, "total": total},
        "total": total,
        "truncated": more,
        "next_start": end if more and comments else None,
    }
