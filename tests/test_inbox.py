"""Exercise a realistic review session without using real accounts, files, or network."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastmcp import Client, FastMCP
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from linkedin_mcp import server
from linkedin_mcp.core.context import AppContext, clear_context, set_context
from linkedin_mcp.core.exceptions import LinkedInAuthError
from linkedin_mcp.services.browser_inbox import BrowserComment, BrowserPreview
from linkedin_mcp.services.inbox import scan, set_status
from linkedin_mcp.services.triage import triage

POST = "urn:li:activity:111"
OTHER = "urn:li:activity:222"


def thread(mid="m1", body="Can you send a proposal?", direction="inbound"):
    return {
        "conversation_id": "thread-1",
        "title": "Contact",
        "mailbox_urn": "account",
        "participants": [],
        "is_group_chat": False,
        "unread_count": 0,
        "last_message": {
            "body": body,
            "message_id": mid,
            "direction": direction,
            "sender_name": "Contact",
            "delivered_at": 1700000000000,
        },
    }


@pytest.fixture
async def ctx(tmp_path):
    settings = SimpleNamespace(
        linkedin=SimpleNamespace(profile_id=None),
        features=SimpleNamespace(messaging_enabled=True),
        rate_limit=SimpleNamespace(requests_per_minute=15),
    )
    app = AppContext(
        settings=settings,
        db_engine=create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/inbox.db"),
        messaging_client=AsyncMock(),
        data_provider=AsyncMock(),
    )
    app.messaging_client.mailbox_public_id = "owner"
    app.messaging_client.get_conversations.return_value = [thread()]
    app.messaging_client.get_conversation.return_value = {
        "messages": [thread()["last_message"]],
        "has_more": False,
    }
    app.data_provider.get_profile_posts.return_value = {
        "data": [{"urn": POST, "text": "A post", "numComments": 4}],
        "source": "fixture",
    }
    app.data_provider.get_post_comments.return_value = {
        "data": [
            {"id": "c1", "text": "Why does that work?", "actor_public_id": "other"},
            {"id": "c2", "actor_public_id": "owner", "text": "A reply", "parent_comment": "c1"},
            {"id": "c3", "actor_public_id": "peer", "text": "Thanks!"},
            {"id": "c4", "actor_public_id": "owner", "text": "Additional context"},
        ],
        "source": "fixture",
    }
    set_context(app)
    try:
        yield app
    finally:
        clear_context()
        if app.db_engine:
            await app.db_engine.dispose()


async def test_review_records_no_private_data_and_new_inbound_reopens_thread(ctx, tmp_path):
    out = await scan(ctx)
    assert out["success"] and not out["partial"]
    assert out["coverage"][POST]["own_or_answered_excluded"] == 3
    dm, comment = out["items"]
    assert dm["intent"] == "commercial_request" and dm["unread_count"] == 0
    assert comment["comment_id"] == "c3"
    ctx.data_provider.get_profile_posts.assert_awaited_once_with("owner", limit=3)
    assert (await scan(ctx, view="new"))["items"] == []
    assert (await scan(ctx))["summary"]["new_returned"] == 0
    assert (await set_status(ctx, [dm["item_id"]], "done"))["success"]
    assert (await set_status(ctx, [comment["item_id"]], "dismissed"))["success"]
    await ctx.db_engine.dispose()  # Reopen from disk as on server restart.
    assert not (await scan(ctx))["items"]
    assert [i["status"] for i in (await scan(ctx, view="all"))["items"]] == ["done", "dismissed"]
    ctx.messaging_client.get_conversations.return_value = [thread("m2")]
    new = (await scan(ctx, view="new"))["items"]
    assert len(new) == 1 and new[0]["message_id"] == "m2"
    async with ctx.db_engine.connect() as conn:
        rows = (await conn.execute(text("select * from inbox_receipts"))).all()
        assert len(rows) == 3
        assert all(len(row) == 2 and len(row[0]) == 32 for row in rows)
    stored = (tmp_path / "inbox.db").read_bytes()
    for private in (b"proposal", b"Thanks", b"Contact", b"thread-1", b"urn:li"):
        assert private not in stored
    ctx.messaging_client.send_message_headless.assert_not_called()
    ctx.messaging_client.mark_conversation_as_seen.assert_not_called()


async def test_preview_and_small_pages_do_not_consume_unreturned_items(ctx):
    assert (await scan(ctx, record=False))["recorded"] == 0
    page = await scan(ctx, view="new", limit=1)
    assert page["summary"]["remaining_in_window"] == 1 and page["recorded"] == 1
    second = await scan(ctx, view="new", limit=1)
    assert second["items"][0]["channel"] == "comment"
    assert not (await scan(ctx, view="new"))["items"]
    key = page["items"][0]["item_id"]
    assert not (await set_status(ctx, [key, "missing"], "done"))["success"]
    assert len((await scan(ctx))["items"]) == 2
    await set_status(ctx, [key], "done")
    await set_status(ctx, [key], "open")
    assert len((await scan(ctx))["items"]) == 2


async def test_overlapping_new_checks_serialize_observation(ctx):
    results = await asyncio.gather(scan(ctx, view="new"), scan(ctx, view="new"))
    assert sorted(r["recorded"] for r in results) == [0, 2]


async def test_failure_is_not_empty_and_one_failed_channel_preserves_others(ctx):
    browser = ctx.messaging_client
    browser.get_conversations.side_effect = LinkedInAuthError("sensitive login details")
    result = await scan(ctx, post_urns=[POST])
    assert result["success"] and result["partial"] and "sensitive" not in str(result)
    assert "linkedin-mcp-auth browser" in result["coverage"]["dms"]["error"]
    assert ctx.messaging_client is None
    browser.close.assert_awaited_once()
    ctx.data_provider.get_post_comments.side_effect = RuntimeError("sensitive error")
    result = await scan(ctx, conversation_limit=0, profile_id="owner")
    assert not result["success"] and result["partial"] and "sensitive" not in str(result)
    ctx.data_provider.get_post_comments.side_effect = None
    ctx.data_provider.get_post_comments.return_value = {"data": []}
    empty = await scan(ctx, conversation_limit=0, post_urns=[POST])
    assert empty["success"] and not empty["items"] and not empty["partial"]


async def test_post_level_failure_and_reported_count_gap(ctx):
    ctx.data_provider.get_post_comments.side_effect = [
        {"data": [{"id": "c1", "text": "Our question?"}]},
        TimeoutError(),
    ]
    result = await scan(ctx, conversation_limit=0, post_urns=[POST, POST, OTHER])
    assert result["success"] and result["partial"]
    assert result["coverage"][POST]["success"] and not result["coverage"][OTHER]["success"]
    assert result["items"][0]["direction"] == "unknown"
    assert not result["items"][0]["draft_recommended"]
    ctx.data_provider.get_post_comments.side_effect = None
    ctx.data_provider.get_post_comments.return_value = {"data": []}
    result = await scan(ctx, conversation_limit=0, profile_id="owner")
    assert result["coverage"][POST]["truncated"] and result["partial"]


async def test_no_database_is_explicitly_degraded(ctx):
    await ctx.db_engine.dispose()
    ctx.db_engine = None
    report = await scan(ctx, view="new", post_limit=0)
    assert report["warnings"] and report["partial"]
    assert report["items"][0]["is_new"] is None
    assert report["recorded"] == 0
    assert not (await set_status(ctx, ["a"], "done"))["success"]


async def test_outgoing_and_missing_previews(ctx):
    ctx.messaging_client.get_conversations.return_value = [
        thread(direction="outbound"),
        {**thread(), "last_message": None, "last_message_preview": "Hi"},
    ]
    result = await scan(ctx, post_limit=0)
    assert result["coverage"]["dms"]["outbound_excluded"] == 1
    assert not result["items"][0]["draft_recommended"]
    assert not (await scan(ctx, post_limit=0, view="new"))["items"]


@pytest.mark.parametrize(
    "args",
    [
        {"post_limit": 0, "conversation_limit": 0},
        {"post_urns": []},
        {"post_urns": ["dms"]},
        {"post_urns": [POST, "invalid"]},
        {"post_limit": 11},
        {"comments_per_post": 0},
        {"limit": 0},
        {"conversation_limit": 101},
    ],
)
async def test_invalid_bounds_do_not_touch_network(ctx, args):
    assert not (await scan(ctx, **args))["success"]
    ctx.messaging_client.get_conversations.assert_not_called()
    ctx.data_provider.get_profile_posts.assert_not_called()


@pytest.mark.parametrize(
    ("message", "intent", "priority", "draft"),
    [
        ("Can you give me ballpark figures?", "commercial_request", "high", True),
        ("I’d like to compare notes", "meeting_request", "high", True),
        ("I could introduce you to the team", "introduction", "high", True),
        ("We help teams hire. Can we schedule a call?", "pitch", "low", False),
        ("No thanks, please remove me", "opt_out", "low", False),
        ("STOP", "opt_out", "low", False),
        ("Please stop!", "opt_out", "low", False),
        ("Don't call me about your rates", "opt_out", "low", False),
        ("Don't contact me about your pricing.", "opt_out", "low", False),
        ("I'd like a refund", "sensitive", "high", False),
        ("Where should I start?", "question", "normal", True),
        ("", "missing_text", "normal", False),
    ],
)
def test_evidence_driven_sales_routing(message, intent, priority, draft):
    info = triage(message, direction="inbound", public=True)
    assert (info["intent"], info["priority"], info["draft_recommended"]) == (
        intent,
        priority,
        draft,
    )
    if draft:
        assert "public" in info["next_step"]


async def test_host_observations_never_use_browser_or_providers(ctx):
    preview = BrowserPreview(
        thread="Peer", text="Can you share a quote?", direction="inbound", displayed_time="5m"
    )
    reply = BrowserComment(post_urn=POST, author="Writer", text="Thanks", is_self=True)
    args = {"profile_id": "owner", "browser_previews": [preview], "browser_comments": [reply]}
    result = await scan(ctx, **args)
    assert result["partial"] and result["items"][0]["source"] == "browser_observation"
    assert result["summary"]["returned"] == 1
    assert "conversation_id" not in result["items"][0]
    preview.displayed_time = "1d"
    args["profile_id"] = "https://www.linkedin.com/in/Owner/"
    assert not (await scan(ctx, view="new", **args))["items"]
    ctx.settings.features.messaging_enabled = False
    assert not (await scan(ctx, post_limit=0, profile_id="owner", browser_previews=[preview]))[
        "success"
    ]
    ctx.messaging_client.get_conversations.assert_not_called()
    ctx.data_provider.get_profile_posts.assert_not_called()


async def test_fastmcp_tools_drafts_and_send_guards(ctx):
    # Use actual registered tools and MCP schemas, with an isolated lifespan.
    mcp = FastMCP("Inbox test")
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    for name in (
        "send_message",
        "reply_to_conversation",
        "prepare_dm_reply",
        "create_comment",
        "check_linkedin_inbox",
        "set_inbox_status",
        "get_conversations",
        "get_conversation_details",
    ):
        mcp.add_tool(tools[name])
    async with Client(mcp) as client:

        async def call(name, **kwargs):
            return (await client.call_tool(name, kwargs)).data

        r = await call(
            "check_linkedin_inbox",
            profile_id="owner",
            post_limit=0,
            browser_previews=[
                {
                    "thread": "Person",
                    "direction": "inbound",
                    "group": False,
                    "text": "Could we talk?",
                }
            ],
        )
        assert r["items"][0]["priority"] == "high"
        assert (await call("set_inbox_status", item_ids=[r["items"][0]["item_id"]], status="done"))[
            "success"
        ]
        assert (await call("get_conversations"))["count"] == 1
        ctx.messaging_client.get_conversation_details.return_value = {
            "success": False,
            "error": "ambiguous",
        }
        assert not (await call("get_conversation_details", profile_id="ambiguous"))["success"]
        brief = await call("prepare_dm_reply", conversation_id="thread-1")
        assert brief["success"] and brief["expected_last_message_id"] == "m1"
        assert brief["brief"]["draft_recommended"]
        assert not (await call("send_message", recipients=["recipient"], text="test"))["success"]
        assert not (await call("create_comment", post_urn=POST, text="test"))["success"]
        reply = {"conversation_id": "thread-1", "text": "reviewed response"}
        assert not (await call("reply_to_conversation", **reply))["success"]
        assert not (
            await call(
                "reply_to_conversation", **reply, confirm_send=True, expected_last_message_id="old"
            )
        )["success"]
        ctx.messaging_client.send_message_headless.assert_not_called()
        ctx.messaging_client.send_message_headless.return_value = {"success": True}
        assert (
            await call(
                "reply_to_conversation", **reply, confirm_send=True, expected_last_message_id="m1"
            )
        )["success"]
        ctx.messaging_client.send_message_headless.assert_awaited_once_with(
            **reply, image_path=None
        )
        ctx.messaging_client.send_message.assert_not_called()


async def test_audience_counts_each_author_once_and_separates_answered_questions(ctx):
    ctx.settings.linkedin.profile_id = "owner"
    ctx.data_provider.get_post_comments.return_value["data"].extend(
        [
            {"id": "c5", "actor_public_id": "peer", "text": "What changed?"},
            {"id": "c6", "actor_public_id": "peer", "text": "Can you send an estimate?"},
        ]
    )
    result = await server.analyze_post_audience(post_urn=POST)
    assert result["audience_analysis"]["total_commenters"] == 2
    assert result["comments_checked"] == 6
    assert result["pending_by_intent"] == {
        "acknowledgment": 1,
        "commercial_request": 1,
        "question": 1,
    }
    assert [item["comment_id"] for item in result["questions_to_review"]] == ["c5"]
    ctx.data_provider.get_post_comments.side_effect = RuntimeError("provider unavailable")
    assert not (await server.analyze_post_audience(post_urn=POST))["success"]


async def test_ambiguous_publication_is_not_retried_via_legacy_client(ctx, monkeypatch):
    from linkedin_mcp.services.linkedin import posts_client

    ctx.official_client = SimpleNamespace(
        is_authenticated=True, _access_token="fixture", scopes=["w_member_social"]
    )
    ctx.linkedin_client = AsyncMock()
    official = Mock()
    official.create_text_post.side_effect = TimeoutError("upstream")
    monkeypatch.setattr(posts_client, "LinkedInPostsClient", lambda **_: official)
    result = await server.create_post("Example", confirm_publish=True)
    assert not result["success"] and "unconfirmed" in result["error"]
    official.create_text_post.assert_called_once()
    ctx.linkedin_client.create_post.assert_not_awaited()
