"""Exercise official analytics and reactions with synthetic LinkedIn responses."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from fastmcp import Client, FastMCP

from linkedin_mcp import server
from linkedin_mcp.config.constants import LINKEDIN_API_VERSION
from linkedin_mcp.core.context import AppContext, clear_context, set_context
from linkedin_mcp.services.linkedin.analytics_client import AnalyticsMetric, LinkedInAnalyticsClient
from linkedin_mcp.services.linkedin.posts_client import LinkedInPostsClient

SHARE = "urn:li:share:123"
UGC = "urn:li:ugcPost:456"
COMMENT = "urn:li:comment:(urn:li:activity:123,987)"
UNION = "com.linkedin.adsexternalapi.memberanalytics.v1.CreatorPostAnalyticsMetricTypeV1"


def response(status=200, **data):
    result = Mock(status_code=status, headers={}, text="sensitive body")
    result.json.return_value = data
    return result


def total(metric, count, entity=None):
    row = {"metricType": metric, "count": count}
    if entity is not None:
        row["targetEntity"] = entity
    return response(elements=[row])


@pytest.fixture
async def host(monkeypatch):
    api = SimpleNamespace(
        is_authenticated=True, scopes=["r_member_postAnalytics"], _access_token="test"
    )
    session = Mock()
    monkeypatch.setattr(requests, "Session", lambda: session)
    mcp = FastMCP("offline")
    for tool in await server.mcp.list_tools():
        if tool.name in {"get_my_post_analytics", "create_reaction", "delete_reaction"}:
            mcp.add_tool(tool)
    set_context(AppContext(settings=SimpleNamespace(), official_client=api))
    try:
        async with Client(mcp) as client:
            yield client, api, session
    finally:
        clear_context()


async def test_two_finders_with_exact_urn_keys_and_zero(host):
    client, _, session = host
    session.get.side_effect = [
        total({UNION: "POST_SAVE"}, 0, {"share": SHARE}),
        total("POST_SAVE", 11, {"ugc": UGC}),
        total("POST_SEND", 12),
    ]
    result = (
        await client.call_tool(
            "get_my_post_analytics",
            {
                "post_urns": [SHARE, UGC, SHARE],
                "metrics": ["POST_SAVE", "POST_SAVE"],
            },
        )
    ).data
    assert result["success"] and not result["partial"]
    assert result["analytics"] == {SHARE: {"saves": 0}, UGC: {"saves": 11}}
    assert result["post_urns_checked"] == [SHARE, UGC]
    result = (
        await client.call_tool(
            "get_my_post_analytics",
            {
                "aggregate": True,
                "metrics": ["POST_SEND"],
            },
        )
    ).data
    assert result["analytics"] == {"me": {"sends": 12}}
    calls = session.get.call_args_list
    assert [call.args[0].split("?")[1] for call in calls] == [
        "q=entity&entity=(share:urn%3Ali%3Ashare%3A123)&queryType=POST_SAVE&aggregation=TOTAL",
        "q=entity&entity=(ugc:urn%3Ali%3AugcPost%3A456)&queryType=POST_SAVE&aggregation=TOTAL",
        "q=me&queryType=POST_SEND&aggregation=TOTAL",
    ]
    assert calls[0].kwargs["headers"]["LinkedIn-Version"] == LINKEDIN_API_VERSION
    assert calls[0].kwargs["timeout"] and calls[0].kwargs["allow_redirects"] is False


async def test_discovery_explicit_access_and_default_metrics(host):
    _, api, session = host
    denied = await server.get_my_post_analytics()
    assert not denied["success"] and "aggregate" in denied["error"]
    api.scopes.append("r_member_social")
    session.get.side_effect = [
        response(sub="owner"),
        response(elements=[{"id": SHARE}]),
        total("IMPRESSION", 100, SHARE),
        total("MEMBERS_REACHED", 75, SHARE),
        total("RESHARE", 0, SHARE),
        total("REACTION", 5, SHARE),
        total("COMMENT", 3, SHARE),
    ]
    data = await server.get_my_post_analytics()
    assert data["analytics"][SHARE]["engagement_rate"] == 8
    assert data["coverage"] == {"requested": 5, "attempted": 5, "received": 5}
    assert session.get.call_args_list[1].kwargs["params"]["count"] == 3


async def test_invalid_or_unauthorized_requests_never_discover_posts(host):
    _, api, session = host
    for kwargs in [
        {"post_urns": []},
        {"post_urns": [SHARE], "aggregate": True},
        {"post_urns": ["urn:li:activity:123"]},
        {"aggregate": True, "metrics": []},
        {"post_urns": [f"urn:li:share:{i}" for i in range(10)], "metrics": list(AnalyticsMetric)},
    ]:
        assert not (await server.get_my_post_analytics(**kwargs))["success"]
    api.scopes.clear()
    assert not (await server.get_my_post_analytics(aggregate=True))["success"]
    session.get.assert_not_called()


@pytest.mark.parametrize(
    "bad",
    [
        response(elements=[]),
        total("COMMENT", 1, UGC),
        total("POST_SAVE", 8, SHARE),
        total("COMMENT", True, SHARE),
        total("COMMENT", -1, SHARE),
        total("COMMENT", 12),
        response(elements=[{}, {}]),
        response(403),
        requests.Timeout("private credentials"),
    ],
)
def test_missing_wrong_or_unavailable_never_becomes_zero(bad):
    client = LinkedInAnalyticsClient("test")
    client._session = Mock()
    client._session.get.side_effect = [bad]
    result = client.analytics_report([SHARE], [AnalyticsMetric.COMMENT])
    assert not result["success"] and result["errors"] and result["analytics"] == {}
    assert "private credentials" not in str(result) and "sensitive body" not in str(result)


async def test_rate_limit_stops_remaining_requests_and_preserves_verified_counts(host):
    _, _, session = host
    session.get.side_effect = [total("IMPRESSION", 0, SHARE), response(429)]
    result = await server.get_my_post_analytics([SHARE, UGC])
    assert result["success"] and result["partial"]
    assert result["coverage"] == {"requested": 10, "attempted": 2, "received": 1}
    assert result["analytics"] == {SHARE: {"impressions": 0}}
    assert result["errors"][0]["status_code"] == 429
    assert result["post_urns_checked"] == [SHARE]


async def test_reaction_confirmation_scope_and_composite_key(host):
    client, api, session = host
    for tool, flag in [("create_reaction", "confirm_send"), ("delete_reaction", "confirm_delete")]:
        params = {"target_urn": COMMENT}
        preview = (await client.call_tool(tool, params)).data
        assert not preview["success"] and preview["confirmation_required"] == flag
        denied = (await client.call_tool(tool, {**params, flag: True})).data
        assert not denied["success"] and "w_member_social_feed" in denied["error"]
    assert not session.mock_calls
    api.scopes = ["w_member_social_feed"]
    session.get.return_value = response(sub="owner")
    session.post.return_value = response(201)
    session.delete.return_value = response(204)
    result = await server.create_reaction(COMMENT, "Love", True)
    assert result["success"] and session.post.call_args.kwargs["json"] == {
        "root": COMMENT,
        "reactionType": "EMPATHY",
    }
    assert (await server.delete_reaction(COMMENT, True))["success"]
    assert session.delete.call_args.args[0].endswith(
        "(actor:urn%3Ali%3Aperson%3Aowner,entity:urn%3Ali%3Acomment%3A%28urn%3Ali%3Aactivity%3A123%2C987%29)"
    )


def test_reaction_conflict_and_timeout_never_report_delivery():
    client = LinkedInPostsClient("test", "urn:li:person:me")
    client._session = Mock()
    client._session.post.side_effect = [response(409), requests.Timeout("credential")]
    client._session.delete.return_value = response(404)
    assert not client.create_reaction("123")["success"]
    assert not client.create_reaction(SHARE, "MAYBE")["success"]
    assert client.create_reaction(SHARE)["delivery"] == "rejected"
    assert client.create_reaction(SHARE)["delivery"] == "unconfirmed"
    assert client._session.post.call_count == 2
    assert not client.delete_reaction(SHARE)["success"]


def test_official_comment_review_is_for_profile_management():
    from linkedin_mcp.services.inbox import pending_comments

    comment = {
        "id": "123",
        "is_self": False,
        "text": "Could you share an estimate?",
        "created_at": None,
    }
    (item,) = pending_comments({"urn": SHARE}, [comment], source="official_api")
    assert item["source"] == "official_api"
    assert item["intent"] == "question" and item["priority"] == "normal"
