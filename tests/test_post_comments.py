"""Exercise post discovery and comment snapshots with offline provider responses."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from linkedin_mcp.services.linkedin.data_provider import LinkedInDataProvider
from linkedin_mcp.services.linkedin.fresh_data_client import FreshLinkedInDataClient
from linkedin_mcp.services.linkedin.post_comments import read_my_posts, read_post_comments
from linkedin_mcp.services.linkedin.posts_client import LinkedInPostsClient
from linkedin_mcp.services.linkedin.professional_network_data_client import (
    ProfessionalNetworkDataClient,
)

ACTIVITY = "urn:li:activity:123"
SHARE = "urn:li:share:456"
COMMENT = "urn:li:comment:(urn:li:activity:123,789)"


def context(provider=None, official=None):
    return SimpleNamespace(data_provider=provider, official_client=official, linkedin_client=None)


def oauth():
    return SimpleNamespace(
        _access_token="fake",
        is_authenticated=True,
        scopes=["r_member_social_feed", "r_member_social"],
        get_my_profile=Mock(return_value={"id": "alice"}),
    )


def response(data, status=200):
    return Mock(status_code=status, json=Mock(return_value=data), text="provider response")


async def test_nested_own_profile_and_post_shapes():
    provider = AsyncMock()
    provider.get_own_profile.return_value = {"data": {"miniProfile": {"publicIdentifier": "Alice"}}}
    provider.get_profile_posts.return_value = {
        "data": [
            {
                "urn": ACTIVITY,
                "commentary": {"text": {"text": "An update"}},
                "engagement": {"comments": 2, "likes": 3},
                "posted_at": "2026-01-01T00:00:00Z",
            },
            {"post_url": "https://www.linkedin.com/feed/update/urn%3Ali%3Ashare%3A456/"},
            {},
        ],
        "source": "pnd_api",
    }

    result = await read_my_posts(context(provider))
    assert result["success"] and result["truncated"] and result["warnings"]
    assert result["profile_id"] == "alice"
    assert [row["urn"] for row in result["posts"]] == [ACTIVITY, SHARE]
    assert result["posts"][0] == {
        "urn": ACTIVITY,
        "text": "An update",
        "created_at": 1767225600000,
        "comments": 2,
        "reactions": 3,
        "has_media": False,
    }
    provider.get_profile_posts.assert_awaited_once_with("alice", limit=10)


async def test_explicit_profile_is_never_swapped_for_another_account():
    provider = AsyncMock()
    provider.get_profile_posts.return_value = {"success": False, "posts": []}
    client = oauth()
    result = await read_my_posts(
        context(provider, client), profile_id="https://www.linkedin.com/in/Bob/"
    )
    assert not result["success"]
    provider.get_profile_posts.assert_awaited_once_with("bob", limit=10)
    provider.get_own_profile.assert_not_awaited()
    client.get_my_profile.assert_not_called()


async def test_official_discovery_uses_member_identity_and_distinguishes_denial():
    with patch(
        "requests.Session.get",
        side_effect=[
            response({"elements": [{"id": SHARE, "commentary": "A post"}]}),
            response({"elements": []}),
            response({}, status=403),
            response({}),
        ],
    ) as get:
        result = await read_my_posts(context(official=oauth()))
        assert result["profile_id"] == "urn:li:person:alice"
        assert result["posts"][0]["urn"] == SHARE
        assert get.call_args.kwargs["params"]["author"] == result["profile_id"]
        assert get.call_args.kwargs["headers"]["LinkedIn-Version"] == "202611"
        assert get.call_args.kwargs["timeout"]
        assert (await read_my_posts(context(official=oauth())))["success"]
        assert not (await read_my_posts(context(official=oauth())))["success"]
        assert not (await read_my_posts(context(official=oauth())))["success"]


async def test_official_comments_include_nested_replies_and_self_identity():
    parent = {
        "actor": "urn:li:person:bob",
        "actorInfo": {"name": "Bob"},
        "commentUrn": COMMENT,
        "created": {"time": 1767225600000},
        "message": {"text": "How much?"},
        "commentsSummary": {"totalFirstLevelComments": 1},
    }
    child = {
        "id": "911",
        "actor": "urn:li:person:alice",
        "created": {"time": 1767225601000},
        "message": {"text": "Let's chat."},
    }
    with patch(
        "requests.Session.get",
        side_effect=[
            response({"elements": [parent]}),
            response({"elements": [child]}),
        ],
    ) as get:
        result = await read_post_comments(context(official=oauth()), SHARE)
    assert get.call_count == 2
    assert "urn%3Ali%3Acomment%3A%28urn%3Ali%3Aactivity%3A123%2C789%29" in get.call_args.args[0]
    assert result["success"] and not result["truncated"]
    assert result["count"] == 2
    reply, top = result["comments"]
    assert reply["is_self"] is True and reply["parent_comment"] == COMMENT
    assert top["actor_name"] == "Bob" and top["is_self"] is False
    assert top["id"] == "789" and top["urn"] == COMMENT
    assert top["text"] == "How much?" and "_raw" not in top


async def test_official_reply_failures_preserve_top_level_and_report_gaps():
    rows = [
        {
            "id": str(i),
            "commentUrn": f"urn:li:comment:({ACTIVITY},{i})",
            "commentsSummary": {"totalFirstLevelComments": 2},
        }
        for i in range(1, 8)
    ]
    with patch(
        "requests.Session.get", side_effect=[response({"elements": rows})] + [response({}, 403)] * 3
    ) as get:
        result = await read_post_comments(context(official=oauth()), SHARE)
    assert result["success"] and result["count"] == 7
    assert result["truncated"] and result["warnings"]
    assert get.call_count == 4  # one page plus a bounded number of reply checks


@pytest.mark.parametrize(("payload", "status"), [({}, 404), ({}, 200), ({"elements": []}, 429)])
async def test_official_error_is_never_an_empty_success(payload, status):
    with patch("requests.Session.get", return_value=response(payload, status)):
        result = await read_post_comments(context(official=oauth()), SHARE)
    assert not result["success"] and result["error"] and result["warnings"]


async def test_official_falls_back_to_recent_provider_without_changing_post_type():
    pnd = ProfessionalNetworkDataClient("fake")
    pnd._make_request = AsyncMock()
    fresh = FreshLinkedInDataClient("fake")
    http = AsyncMock()
    http.get.side_effect = [
        response(
            {
                "data": [
                    {
                        "comment_id": 1,
                        "text": "Question",
                        "commenter_name": "Alice",
                        "commenter_linkedin_url": "https://www.linkedin.com/in/Other",
                        "posted_at_timestamp": 1767225600,
                        "num_replies": 1,
                        "replies": [
                            {
                                "id": 2,
                                "text": "Thanks",
                                "time": "2026-01-01T00:00:01Z",
                                "commenter_linkedin_url": "https://www.linkedin.com/in/Alice/?trk=share",
                            }
                        ],
                    },
                ]
            }
        ),
        response({"data": []}),
    ]
    fresh._get_client = AsyncMock(return_value=http)
    provider = LinkedInDataProvider(pnd_client=pnd, fresh_data_client=fresh)
    with patch.object(
        LinkedInPostsClient, "get_post_comments", return_value={"success": False, "comments": []}
    ):
        result = await read_post_comments(context(provider, oauth()), SHARE, profile_id="alice")
    assert result["success"] and result["warnings"] and not result["truncated"]
    pnd._make_request.assert_not_awaited()
    assert result["source"] == "fresh_data_api"
    assert http.get.await_args_list[0].kwargs["params"] == {
        "urn": SHARE,
        "sort_by": "Most recent",
        "page": 0,
    }
    reply, parent = result["comments"]
    assert reply["is_self"] and reply["parent_comment"] == "1"
    assert parent["created_at"] == 1767225600000
    assert parent["is_self"] is False  # Matching display names never imply identity.


@pytest.mark.parametrize("source", ["pnd", "fresh"])
async def test_provider_valid_empty_pages_are_distinct_from_errors(source):
    if source == "pnd":
        client = ProfessionalNetworkDataClient("fake")
        client._make_request = AsyncMock(
            side_effect=[{"data": []}, {"data": []}, None, {"error": True, "data": []}]
        )
        provider = LinkedInDataProvider(pnd_client=client)
    else:
        client = FreshLinkedInDataClient("fake")
        http = AsyncMock()
        http.get.side_effect = [
            response({"data": []}),
            response({"data": []}),
            response({}, 500),
            response({}),
        ]
        client._get_client = AsyncMock(return_value=http)
        provider = LinkedInDataProvider(fresh_data_client=client)
    provider._init_headless_if_needed = AsyncMock(side_effect=AssertionError("Unsupported"))
    ctx = context(provider)
    assert (await read_post_comments(ctx, ACTIVITY))["success"]
    assert (await read_my_posts(ctx, profile_id="alice"))["success"]
    assert not (await read_post_comments(ctx, ACTIVITY))["success"]
    assert not (await read_my_posts(ctx, profile_id="alice"))["success"]
    provider._init_headless_if_needed.assert_not_awaited()
    if source == "fresh":
        assert http.get.await_args_list[0].kwargs["params"]["sort_by"] == "Most recent"


async def test_missing_id_has_stable_deduplication_and_relative_time_is_unknown():
    provider = AsyncMock()
    row = {"text": "Thanks", "author": {"name": "Alice"}, "posted_at": "3h"}
    provider.get_post_comments.return_value = {"data": [row, row], "source": "fresh_data_api"}
    result = await read_post_comments(context(provider), ACTIVITY, limit=2)
    assert result["success"] and result["count"] == 1 and result["truncated"]
    item = result["comments"][0]
    assert item["is_self"] is None and item["created_at"] is None
    assert item["id"].startswith("fingerprint:") and item["urn"] is None
    row["posted_at"] = "4h"
    again = await read_post_comments(context(provider), ACTIVITY)
    assert again["comments"][0]["id"] == item["id"]


@pytest.mark.parametrize(
    "result", [None, {}, {"success": False, "data": []}, {"data": [{}]}, {"data": "oops"}]
)
async def test_invalid_provider_response_cannot_clear_inbox(result):
    provider = AsyncMock()
    provider.get_post_comments.return_value = result
    assert not (await read_post_comments(context(provider), ACTIVITY))["success"]


async def test_invalid_inputs_do_not_trigger_any_reads():
    provider = AsyncMock()
    ctx = context(provider)
    for urn in ("", "urn:li:person:123", ACTIVITY + "?other=1"):
        assert not (await read_post_comments(ctx, urn))["success"]
    assert not (await read_post_comments(ctx, ACTIVITY, limit=0))["success"]
    assert not (await read_my_posts(ctx, count=101))["success"]
    assert provider.mock_calls == []


async def test_profile_posts_use_only_recognizable_urls_and_exact_social_counts():
    client = ProfessionalNetworkDataClient("fake")
    client._make_request = AsyncMock(
        return_value={
            "data": [
                {
                    "urn": "123",
                    "post_url": "https://www.linkedin.com/posts/abc-activity-123-Hx/?ref=hi",
                    "num_comments": "4",
                    "num_likes": "3K",
                },
                {"urn": SHARE, "num_comments": {}, "num_likes": 0},
                {"urn": "789", "post_url": "https://example.org/feed/update/urn:li:activity:789"},
            ]
        }
    )
    result = await read_my_posts(
        context(LinkedInDataProvider(pnd_client=client)), profile_id="alice"
    )
    assert result["count"] == 2 and result["truncated"]
    post, other = result["posts"]
    assert post["urn"] == ACTIVITY and post["comments"] == 4 and post["reactions"] is None
    assert other["comments"] is None and other["reactions"] == 0


async def test_repeated_rapidapi_page_stops_without_spending_limit_requests():
    client = FreshLinkedInDataClient("fake")
    http = AsyncMock()
    http.get.return_value = response({"data": [{"comment_id": 1, "text": "Repeat"}]})
    client._get_client = AsyncMock(return_value=http)
    result = await read_post_comments(
        context(LinkedInDataProvider(fresh_data_client=client)), ACTIVITY
    )
    assert not result["success"]
    assert http.get.await_count == 2


async def test_unusable_identity_and_date_fields_do_not_break_a_valid_comment():
    provider = AsyncMock()
    provider.get_post_comments.return_value = {
        "data": [
            {
                "comment_id": 1,
                "text": "Hello",
                "author": {"profile_url": "https://[invalid"},
                "posted_at": 10**400,
                "parent_comment": {"urn": COMMENT},
            },
        ]
    }
    result = await read_post_comments(context(provider), ACTIVITY)
    assert result["success"]
    row = result["comments"][0]
    assert row["created_at"] is None and row["is_self"] is None and row["parent_comment"] is None


async def test_oauth_permission_failure_uses_mailbox_fallback_unless_profile_is_explicit():
    provider = AsyncMock()
    provider.get_profile_posts.return_value = {"source": "pnd_api", "data": []}
    with patch("requests.Session.get", return_value=response({}, 403)):
        result = await read_my_posts(context(provider, oauth()), fallback_profile_id="mailbox")
    assert result["success"] and result["warnings"] and result["profile_id"] == "mailbox"
    provider.get_own_profile.assert_not_awaited()
    provider.get_profile_posts.assert_awaited_once_with("mailbox", limit=10)
    selected = await read_my_posts(
        context(provider, oauth()), profile_id="selected", fallback_profile_id="mailbox"
    )
    assert selected["profile_id"] == "selected"


@pytest.mark.parametrize("status", [403, 404, 429, 500])
async def test_error_response_bodies_and_credentials_stay_out_of_results_and_logs(
    status, capsys, caplog
):
    secret = "SYNTHETIC-CANARY"
    denied = response({"message": secret}, status=status)
    denied.text = secret
    pnd = ProfessionalNetworkDataClient(secret)
    fresh = FreshLinkedInDataClient(secret)
    http = AsyncMock()
    http.get.return_value = denied
    pnd._get_client = AsyncMock(return_value=http)
    fresh._get_client = AsyncMock(return_value=http)
    provider = LinkedInDataProvider(pnd_client=pnd, fresh_data_client=fresh)
    with patch("requests.Session.get", return_value=denied):
        result = await read_post_comments(context(provider, oauth()), SHARE)
    assert not result["success"]
    activity = await read_post_comments(context(provider), ACTIVITY)
    assert not activity["success"]
    if status in {403, 404, 429}:
        assert any("PND" in w and str(status) in w for w in activity["warnings"])
        assert any("Fresh Data" in w and str(status) in w for w in activity["warnings"])
    out, err = capsys.readouterr()
    assert secret not in repr(result) + repr(activity) + out + err + caplog.text


async def test_pnd_v1_profile_activity_comments_and_masked_self_replies():
    """Synthetic values following the published PND v1 profile and comment examples."""
    pnd = ProfessionalNetworkDataClient("fake")
    post_url = f"https://www.linkedin.com/feed/update/{ACTIVITY}/"
    parent = f"{post_url}?commentUrn=urn%3Ali%3Acomment%3A%28activity%3A123%2C789%29"
    child = f"{parent}&replyUrn=urn%3Ali%3Acomment%3A%28activity%3A123%2C790%29"
    post = {
        "urn": "123",
        "postUrl": post_url,
        "text": "A post",
        "postedDateTimestamp": 1767225600000,
        "totalReactionCount": 45,
        "commentsCount": 2,
        "author": {"username": "alice", "id": 99},
    }
    pnd._make_request = AsyncMock(
        side_effect=[
            {
                "success": True,
                "data": [
                    {**post, "reposted": True},
                    {**post, "author": {"username": "other", "id": 10}},
                    post,
                ],
            },
            {
                "success": True,
                "data": [
                    {
                        "permalink": parent,
                        "createdAt": 1767225601000,
                        "text": "Question",
                        "author": {
                            "name": "Bob",
                            "username": "ACoAabc",
                            "id": "77",
                            "title": "Director",
                        },
                    }
                ],
                "paginationToken": "token",
                "totalPage": 2,
                "total": 2,
            },
            {
                "success": True,
                "data": [
                    {
                        "permalink": child,
                        "createdAt": 1767225602000,
                        "text": "Thanks",
                        "author": {"name": "Alice", "username": "ACoAxyz", "id": "99"},
                    }
                ],
            },
        ]
    )
    ctx = context(LinkedInDataProvider(pnd_client=pnd))
    found = await read_my_posts(ctx, profile_id="alice")
    assert found["success"] and found["count"] == 1 and found["warnings"]
    post = found["posts"][0]
    assert post["author_id"] == "99" and post["urn"] == ACTIVITY
    assert post["reactions"] == 45 and post["comments"] == 2
    assert post["created_at"] == 1767225600000
    page = await read_post_comments(
        ctx, post["urn"], profile_id="alice", profile_member_id=post["author_id"]
    )
    assert page["count"] == 2
    reply, question = page["comments"]
    assert question["id"] == "789" and question["urn"] == COMMENT
    assert question["actor_name"] == "Bob" and question["is_self"] is False
    assert reply["id"] == "790" and reply["parent_comment"] == COMMENT and reply["is_self"] is True
    assert reply["created_at"] == 1767225602000
    calls = pnd._make_request.await_args_list
    assert calls[0].args == ("GET", "/get-profile-posts")
    assert calls[0].kwargs["params"] == {"username": "alice", "start": 0}
    assert calls[1].args == ("GET", "/get-profile-posts-comments")
    assert calls[1].kwargs["params"] == {"urn": "123", "sort": "mostRecent", "page": 1}
    assert calls[2].kwargs["params"] == {
        "urn": "123",
        "sort": "mostRecent",
        "page": 2,
        "paginationToken": "token",
    }


async def test_pnd_status_and_fresh_access_errors_are_actionable_and_recoverable():
    pnd = ProfessionalNetworkDataClient("fake")
    fresh = FreshLinkedInDataClient("fake")
    http = AsyncMock()
    http.get.side_effect = [response({}, 404), response({}, 403)] * 3 + [response({"data": []})]
    pnd._get_client = AsyncMock(return_value=http)
    fresh._get_client = AsyncMock(return_value=http)
    ctx = context(LinkedInDataProvider(pnd_client=pnd, fresh_data_client=fresh))
    with patch("linkedin_mcp.services.linkedin.data_provider.monotonic", return_value=1):
        for _ in range(3):
            result = await read_my_posts(ctx, profile_id="alice")
            assert not result["success"]
            assert any("PND" in w and "404" in w for w in result["warnings"])
            assert any(
                "Fresh Data" in w and "403" in w and "subscription" in w for w in result["warnings"]
            )
        paused = await read_my_posts(ctx, profile_id="alice")
        assert not paused["success"] and any("Paused" in w for w in paused["warnings"])
        assert http.get.await_count == 6
    with patch("linkedin_mcp.services.linkedin.data_provider.monotonic", return_value=303):
        recovered = await read_my_posts(ctx, profile_id="alice")
        assert recovered["success"] and recovered["source"] == "pnd_api"


async def test_pnd_filters_reposts_before_limit_and_unwraps_inline_reply_identity():
    pnd = ProfessionalNetworkDataClient("fake")
    url = f"https://www.linkedin.com/feed/update/{ACTIVITY}"
    parent = f"{url}?commentUrn=urn%3Ali%3Acomment%3A%28activity%3A123%2C789%29"
    child = f"{parent}&replyUrn=urn%3Ali%3Acomment%3A%28activity%3A123%2C790%29"
    pnd._make_request = AsyncMock(
        side_effect=[
            {
                "success": True,
                "data": [
                    {
                        "urn": "888",
                        "postUrl": "https://www.linkedin.com/feed/update/urn:li:activity:888",
                        "reposted": True,
                    },
                    {
                        "urn": "889",
                        "postUrl": "https://www.linkedin.com/feed/update/urn:li:activity:889",
                        "author": {"username": "elsewhere"},
                    },
                    {
                        "urn": "123",
                        "postUrl": url,
                        "author": {"username": "alice", "id": 42},
                        "totalSocialActivityCounts": {"numComments": 2, "totalReactionCount": 9},
                    },
                ],
            },
            {
                "success": True,
                "data": [
                    {
                        "text": "Can we chat?",
                        "createdAt": 1767225601000,
                        "permalink": parent,
                        "author": {"name": "Bob", "username": "bob"},
                        "totalSocialActivityCounts": {"numComments": 1, "totalReactionCount": 7},
                        "replies": [
                            {
                                "text": "Yes!",
                                "createdAt": 1767225602000,
                                "permalink": child,
                                "author": {
                                    "name": "Alice",
                                    "username": "alice",
                                    "linkedinUrl": "https://www.linkedin.com/in/alice",
                                },
                                "totalSocialActivityCounts": {
                                    "numComments": 0,
                                    "totalReactionCount": 1,
                                },
                            },
                        ],
                    },
                ],
            },
        ]
    )
    ctx = context(LinkedInDataProvider(pnd_client=pnd))
    found = await read_my_posts(ctx, profile_id="alice", count=1)
    assert found["count"] == 1 and found["posts"][0]["urn"] == ACTIVITY
    assert found["posts"][0]["comments"] == 2 and found["posts"][0]["reactions"] == 9
    page = await read_post_comments(ctx, ACTIVITY, profile_id="alice", profile_member_id="42")
    assert not page["truncated"] and page["count"] == 2
    reply, question = page["comments"]
    assert reply["is_self"] and reply["parent_comment"] == question["urn"] == COMMENT
    assert not question["is_self"]
    assert reply["actor_public_id"] == "alice" and reply["id"] == "790"
    assert reply["engagement"]["likes"] == 1
    assert question["engagement"] == {"likes": 7, "replies": 1}


async def test_pnd_missing_pagination_token_marks_short_response_incomplete():
    pnd = ProfessionalNetworkDataClient("fake")
    pnd._make_request = AsyncMock(return_value={"data": [{"id": "42", "text": "Hi"}], "total": 20})
    result = await read_post_comments(context(LinkedInDataProvider(pnd_client=pnd)), ACTIVITY)
    assert result["success"] and result["count"] == 1 and result["truncated"]


async def test_unauthorized_discovery_skips_identity_and_finder():
    member = oauth()
    member.scopes = ["r_member_social_feed"]
    result = await read_my_posts(context(official=member))
    assert not result["success"] and "post_urns" in str(result["warnings"])
    member.get_my_profile.assert_not_called()
