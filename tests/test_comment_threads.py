"""Offline Comments API contract tests, including a complete in-memory MCP conversation."""

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests
from fastmcp import Client, FastMCP

from linkedin_mcp import server
from linkedin_mcp.services.linkedin.post_comments import read_post_comments
from linkedin_mcp.services.linkedin.posts_client import LinkedInPostsClient

SHARE = "urn:li:share:456"
UGC = "urn:li:ugcPost:789"
ACTIVITY = "urn:li:activity:123"
PARENT = "urn:li:comment:(urn:li:activity:123,111)"
CHILD = "urn:li:comment:(urn:li:activity:123,222)"
ACTOR = "urn:li:person:alice"
BASE = "https://api.linkedin.com/rest/socialActions/"
THREAD_URL = BASE + "urn%3Ali%3Acomment%3A%28urn%3Ali%3Aactivity%3A123%2C111%29/comments"
TEXT = "Thanks! Can we talk on Tuesday?\n(10am CT) #intro"


def response(status, body=None, header_id=None):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(body).encode() if body is not None else b""
    if header_id is not None:
        result.headers["X-RestLi-Id"] = header_id
    return result


def context(*scopes):
    return SimpleNamespace(
        official_client=SimpleNamespace(
            _access_token="synthetic",
            is_authenticated=True,
            scopes=list(scopes),
            get_my_profile=Mock(return_value={"id": "alice"}),
        ),
        data_provider=None,
        linkedin_client=None,
    )


async def test_mcp_read_review_reply_verify_delete(monkeypatch):
    ctx = context("r_member_social_feed", "w_member_social_feed")
    monkeypatch.setattr(server, "get_context", lambda: ctx)
    mcp = FastMCP("Offline comment workflow")
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    for name in (
        "get_comments_official",
        "get_comment_replies",
        "create_comment",
        "delete_comment",
    ):
        mcp.add_tool(tools[name])
    assert tools["get_comment_replies"].annotations.readOnlyHint
    assert tools["delete_comment"].annotations.destructiveHint
    child = {"commentUrn": CHILD, "parentComment": PARENT, "message": {"text": TEXT}}
    with patch(
        "requests.adapters.HTTPAdapter.send",
        side_effect=[
            response(200, {"elements": [{"id": 111, "object": ACTIVITY}]}),
            response(200, {"elements": []}),
            response(200, {"sub": "alice"}),
            response(201, child, "222"),
            response(200, {"elements": [child]}),
            response(204),
        ],
    ) as send:
        async with Client(mcp) as client:

            async def call(name, **kwargs):
                return (await client.call_tool(name, kwargs)).data

            top = await call("get_comments_official", post_urn=SHARE)
            parent = top["comments"][0]["urn"]
            assert parent == PARENT and top["source"] == "official_api"
            assert (await call("get_comment_replies", parent_comment_urn=parent))["comments"] == []
            draft = {"post_urn": SHARE, "text": TEXT, "parent_comment_urn": parent}
            preview = await call("create_comment", **draft)
            assert not preview["success"] and preview["confirmation_required"] == "confirm_send"
            assert preview["preview"] == {"action": "create_comment", "image_path": None, **draft}
            assert send.call_count == 2
            sent = await call("create_comment", **draft, confirm_send=True)
            assert sent["success"] and sent["comment"]["comment_urn"] == CHILD
            replies = await call("get_comment_replies", parent_comment_urn=parent)
            assert replies["comments"][0]["parent_comment"] == parent
            assert replies["comments"][0]["text"] == TEXT
            delete = {"post_urn": SHARE, "comment_id": replies["comments"][0]["urn"]}
            preview = await call("delete_comment", **delete)
            assert not preview["success"] and preview["confirmation_required"] == "confirm_delete"
            assert preview["preview"] == {"action": "delete_comment", **delete}
            assert send.call_count == 5
            assert (await call("delete_comment", **delete, confirm_delete=True))["success"]

    requests_sent = [call.args[0] for call in send.call_args_list]
    assert all(call.kwargs["timeout"] for call in send.call_args_list)
    post_url = BASE + "urn%3Ali%3Ashare%3A456/comments"
    assert [(r.method, r.url) for r in requests_sent] == [
        ("GET", post_url + "?start=0&count=50"),
        ("GET", THREAD_URL + "?start=0&count=50"),
        ("GET", "https://api.linkedin.com/v2/userinfo"),
        ("POST", THREAD_URL),
        ("GET", THREAD_URL + "?start=0&count=50"),
        ("DELETE", post_url + "/222"),
    ]
    sent_request = requests_sent[3]
    assert sent_request.headers["X-Restli-Protocol-Version"] == "2.0.0"
    assert sent_request.headers["LinkedIn-Version"] == LinkedInPostsClient.API_VERSION
    assert json.loads(sent_request.body) == {
        "actor": ACTOR,
        "object": SHARE,
        "parentComment": PARENT,
        "message": {"text": TEXT},
    }


async def test_unavailable_scopes_cannot_post_or_read(monkeypatch):
    ctx = context("w_member_social", "r_member_social")
    monkeypatch.setattr(server, "get_context", lambda: ctx)
    with patch("requests.Session.request") as send:
        result = await server.create_comment(SHARE, TEXT, confirm_send=True)
        assert not result["success"] and "--write-comments" in result["error"]
        assert not (await server.delete_comment(SHARE, "111", confirm_delete=True))["success"]
        result = await server.get_comment_replies(PARENT)
        assert not result["success"] and "--read-comments" in result["error"]
        assert not (await read_post_comments(ctx, SHARE))["success"]
        send.assert_not_called()


def test_top_level_preserves_post_and_full_text_with_header_only_receipt():
    api = LinkedInPostsClient("fake", ACTOR)
    with patch.object(api._session, "post", return_value=response(201, header_id="777")) as post:
        result = api.create_comment(UGC, "i" * 1250)
    assert result["success"] and result["comment_id"] == "777"
    assert result["comment_urn"] is None  # A post ID cannot be used as an activity ID.
    assert post.call_args.args == (BASE + "urn%3Ali%3AugcPost%3A789/comments",)
    assert post.call_args.kwargs["json"] == {
        "actor": ACTOR,
        "message": {"text": "i" * 1250},
        "object": UGC,
    }
    assert post.call_args.kwargs["allow_redirects"] is False


def test_invalid_targets_or_content_never_trigger_a_request(tmp_path):
    api = LinkedInPostsClient("fake")
    with patch("requests.Session.request") as send:
        for post in (ACTIVITY, PARENT, SHARE + "/foo", "123", "", "urn:li:share:"):
            assert not api.create_comment(post, TEXT)["success"]
            assert not api.delete_comment(post, "111")["success"]
        for target in (
            ACTIVITY,
            PARENT + "?",
            "fingerprint:123",
            "",
            "123/45",
            "urn:li:comment:(bad,1)",
        ):
            assert not api.create_comment(SHARE, TEXT, target)["success"]
            assert not api.get_post_comments(target)["success"]
            assert not api.delete_comment(SHARE, target)["success"]
        for text in ("  ", "", "x" * 1251):
            assert not api.create_comment(SHARE, text)["success"]
        for start, count in ((-1, 50), (0, 0), (0, 101)):
            assert not api.get_post_comments(PARENT, start, count)["success"]
        invalid = tmp_path / "image.jpg"
        invalid.write_bytes(b"not an image")
        assert not api.create_comment(SHARE, TEXT, PARENT, invalid)["success"]
        assert not api.create_comment(SHARE, TEXT, image_path=invalid)["success"]
        send.assert_not_called()


def test_upload_failure_never_sends_a_text_only_reply(tmp_path):
    api = LinkedInPostsClient("fake", ACTOR)
    img = tmp_path / "test.gif"
    img.write_bytes(b"GIF89a")
    upload = {"uploadUrl": "https://www.linkedin.com/upload", "image": "urn:li:image:ABC"}
    with (
        patch.object(api, "_initialize_upload", return_value=upload),
        patch.object(api, "_upload_media", side_effect=[False, True]),
        patch.object(
            api._session, "post", return_value=response(201, {"commentUrn": CHILD})
        ) as send,
    ):
        assert not api.create_comment(SHARE, TEXT, PARENT, img)["success"]
        send.assert_not_called()
        assert api.create_comment(SHARE, TEXT, PARENT, img)["success"]
    assert send.call_args.kwargs["json"]["content"] == [{"entity": {"image": upload["image"]}}]


@pytest.mark.parametrize("status", [200, 201, 202, 307, 408, 502, None])
def test_unconfirmed_sends_never_retry_or_echo_raw_errors(status, caplog):
    api = LinkedInPostsClient("fake", ACTOR)
    secret = "CANARY-secret"
    result = response(status, {"message": secret}) if status else requests.Timeout(secret)
    with patch.object(api._session, "post", side_effect=[result]) as send:
        failure = api.create_comment(SHARE, TEXT, PARENT)
    send.assert_called_once()
    assert not failure["success"] and failure["delivery"] == "unconfirmed"
    assert secret not in repr(failure) + caplog.text


def test_conflicting_receipt_and_permission_error_are_distinct():
    api = LinkedInPostsClient("fake", ACTOR)
    with patch.object(
        api._session,
        "post",
        side_effect=[
            response(201, {"commentUrn": CHILD}, "333"),
            response(403, {"message": "CANARY-secret"}),
        ],
    ):
        assert api.create_comment(SHARE, TEXT, PARENT)["delivery"] == "unconfirmed"
        rejected = api.create_comment(SHARE, TEXT, PARENT)
    assert rejected["delivery"] == "rejected" and rejected["status_code"] == 403
    assert "--write-comments" in rejected["error"] and "CANARY-secret" not in repr(rejected)


@pytest.mark.parametrize(
    "body",
    [
        {"commentUrn": PARENT},
        {"commentUrn": "urn:li:comment:(urn:li:activity:999,222)"},
        {"commentUrn": CHILD, "parentComment": CHILD},
        {"commentUrn": CHILD, "actor": "urn:li:person:other"},
        {"commentUrn": CHILD, "object": UGC},
    ],
)
def test_wrong_thread_receipts_are_unconfirmed(body):
    api = LinkedInPostsClient("fake", ACTOR)
    with patch.object(api._session, "post", return_value=response(201, body)) as send:
        failure = api.create_comment(SHARE, TEXT, PARENT)
    send.assert_called_once()
    assert not failure["success"] and failure["delivery"] == "unconfirmed"


def test_unconfirmed_delete_does_not_retry():
    api = LinkedInPostsClient("fake", ACTOR)
    with patch.object(api._session, "delete", side_effect=requests.Timeout("CANARY")) as delete:
        failure = api.delete_comment(SHARE, PARENT)
    delete.assert_called_once()
    assert not delete.call_args.kwargs["allow_redirects"]
    assert "CANARY" not in repr(failure) and failure["delivery"] == "unconfirmed"


def test_paging_and_unknown_total_and_malformed_replies():
    api = LinkedInPostsClient("fake", ACTOR)
    with patch.object(
        api._session,
        "get",
        side_effect=[
            response(200, {"elements": [{"id": 222}], "paging": {"start": 2, "total": 4}}),
            response(200, {"elements": [{"id": 333}]}),
            response(200, {"elements": [{"id": 444, "parentComment": CHILD}]}),
            response(200, {"elements": [{"id": 555, "commentUrn": PARENT}]}),
            response(200, {"elements": [{}]}),
            response(200, {"success": False, "elements": []}),
        ],
    ):
        page = api.get_post_comments(PARENT, start=2, count=1)
        assert page["next_start"] == 3 and page["comments"][0]["parent_comment"] == PARENT
        page = api.get_post_comments(PARENT, start=3, count=1)
        assert page["truncated"] and page["total"] is None and page["next_start"] == 4
        for _ in range(4):
            assert not api.get_post_comments(PARENT)["success"]


async def test_official_snapshot_checks_unknown_threads_with_a_budget_and_reports_gaps():
    ctx = context("r_member_social_feed")
    rows = [{"id": i, "object": ACTIVITY, "createdAt": 1767225600000} for i in range(1, 6)]
    rows[-1]["commentsSummary"] = {"totalFirstLevelComments": 1}
    child = {"id": 222, "actor": ACTOR, "createdAt": 1767225601000}
    with patch(
        "requests.Session.get",
        side_effect=[
            response(200, {"elements": rows}),
            response(200, {"elements": [child], "paging": {"total": 2}}),
            response(200, {"elements": []}),
            response(200, {"elements": []}),
        ],
    ) as get:
        result = await read_post_comments(ctx, SHARE)
    assert get.call_count == 4 and "%2C5%29" in get.call_args_list[1].args[0]
    assert result["truncated"] and any("get_comment_replies" in w for w in result["warnings"])
    assert result["comments"][0]["is_self"] is True
    assert result["comments"][0]["parent_comment"] == f"urn:li:comment:({ACTIVITY},5)"
