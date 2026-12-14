"""Exercise personal analytics through registered MCP tools and offline provider pages."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastmcp import Client, FastMCP

from linkedin_mcp import server
from linkedin_mcp.core.context import AppContext, clear_context, set_context
from linkedin_mcp.services.linkedin.data_provider import LinkedInDataProvider
from linkedin_mcp.services.linkedin.professional_network_data_client import (
    ProfessionalNetworkDataClient,
)

TOOLS = (
    "analyze_my_content_performance",
    "get_my_posting_recommendations",
    "generate_my_content_calendar",
)


def post(day, hour, reactions, comments, **fields):
    # The analyzer reports numeric epoch timestamps in the host's local time.
    timestamp = datetime(2026, 1, day, hour).timestamp()
    return {
        "author": {"username": "owner"},
        "urn": str(int(timestamp)),
        "postedDateTimestamp": int(timestamp * 1000),
        "totalReactionCount": reactions,
        "commentsCount": comments,
        "text": "Short post",
        **fields,
    }


@pytest.fixture
async def analytics():
    pnd = ProfessionalNetworkDataClient("fixture")
    pnd._make_request = AsyncMock(
        return_value={
            "success": True,
            "data": [
                post(5, 10, 999, 999, reposted=True),
                post(6, 13, 34, 6, video={"duration": 45}, text="Detail " * 250 + "#Lifecycle"),
                post(13, 13, 55, 5, video={"duration": 30}),
                post(7, 9, 6, 2),
                post(14, 9, 8, 2),
                post(8, 10, 2, 1, images=["image"]),
            ],
        }
    )
    app = AppContext(
        settings=SimpleNamespace(
            linkedin=SimpleNamespace(profile_id="https://www.linkedin.com/in/Owner/")
        ),
        data_provider=LinkedInDataProvider(pnd_client=pnd, enable_headless=False),
    )
    mcp = FastMCP("Offline analytics")
    registered = {tool.name: tool for tool in await server.mcp.list_tools()}
    for name in TOOLS:
        mcp.add_tool(registered[name])
    set_context(app)
    try:
        async with Client(mcp) as client:
            yield client, app, pnd
    finally:
        clear_context()


async def test_performance_preserves_full_text_media_counts_and_provider_timestamps(analytics):
    client, _, pnd = analytics
    result = (await client.call_tool("analyze_my_content_performance", {"post_limit": 5})).data
    assert result["success"] and result["source"] == "pnd_api"
    pnd._make_request.assert_awaited_once_with(
        "GET", "/get-profile-posts", params={"username": "owner", "start": 0}
    )
    report = result["analysis"]
    assert report["posts_analyzed"] == 5
    assert report["total_reactions"] == 105 and report["total_comments"] == 16
    content = report["content_analysis"]
    assert content["top_hashtags"] == {"Lifecycle": 1}
    assert content["average_engagement_by_length"]["long"] == 40
    assert content["content_type_distribution"] == {"video": 2, "text": 2, "image": 1}
    assert content["best_performing_type"] == "video"
    timing = report["timing_analysis"]
    assert timing["best_days"][0] == {"day": "Tuesday", "avg_engagement": 50}
    assert timing["best_hours"][0] == {"hour": 13, "avg_engagement": 50}


async def test_recommendations_resolve_nested_owner_and_use_measured_engagement(analytics):
    client, app, pnd = analytics
    app.settings.linkedin.profile_id = None
    app.data_provider.get_own_profile = AsyncMock(
        return_value={"data": {"miniProfile": {"publicIdentifier": "owner"}}}
    )
    result = (await client.call_tool("get_my_posting_recommendations", {})).data
    assert result["success"]
    assert result["based_on"] == {"posts_analyzed": 5, "avg_engagement": 24.2}
    assert "Tuesday" in str(result["recommendations"])
    assert "video" in str(result["recommendations"]).lower()
    assert "2x" not in str(result["recommendations"])
    app.data_provider.get_own_profile.assert_awaited_once()
    assert pnd._make_request.await_args.kwargs["params"]["username"] == "owner"


async def test_calendar_uses_ranked_media_and_real_day_and_hour_entries(analytics):
    client, _, _ = analytics
    result = (
        await client.call_tool("generate_my_content_calendar", {"weeks": 2, "posts_per_week": 3})
    ).data
    assert result["success"] and result["based_on"]["posts_analyzed"] == 5
    assert len(result["calendar"]) == 2
    assert (
        datetime.fromisoformat(result["calendar"][0]["week_start"]).date() > datetime.now().date()
    )
    assert all(len(week["posts"]) == 3 for week in result["calendar"])
    strategy = result["strategy"]
    assert strategy["preferred_days"][0] == "Tuesday"
    assert strategy["preferred_times"][0] == "13:00"
    assert strategy["recommended_content_types"][0] == "Video Post"
    posts = result["calendar"][-1]["posts"]
    assert len({entry["date"] for entry in posts}) == 3
    best = next(entry for entry in posts if entry["day"] == "Tuesday")
    assert best["time"] == "13:00" and best["suggested_content_type"] == "Video Post"
    assert datetime.fromisoformat(best["date"]).weekday() == 1


@pytest.mark.parametrize("name", TOOLS)
async def test_failed_post_discovery_does_not_generate_analytics(analytics, name):
    client, _, pnd = analytics
    pnd._make_request.return_value = {"success": False, "data": []}
    result = (await client.call_tool(name, {})).data
    assert result.get("error") and not result.get("success")


async def test_approximate_metrics_do_not_count_as_zero(analytics):
    client, _, pnd = analytics
    pnd._make_request.return_value["data"][1]["commentsCount"] = "1k+"
    report = (await client.call_tool("analyze_my_content_performance", {})).data["analysis"]
    assert report["posts_analyzed"] == 4 and report["posts_excluded"] == 1
    assert report["total_reactions"] == 71
