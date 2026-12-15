"""Exercise member publishing through real MCP tools and a simulated LinkedIn API."""

import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from fastmcp import Client, FastMCP

from linkedin_mcp import server
from linkedin_mcp.services import scheduler
from linkedin_mcp.services.linkedin import posts_client

POST = "urn:li:share:1234"
UPLOAD = "https://www.linkedin.com/dms-uploads/example"
PNG = b"\x89PNG\r\n\x1a\nexample"
MP4 = b"\x00\x00\x00\x20ftyp" + bytes(80_000)


def response(status, *, body=None, **headers):
    result = Mock(status_code=status, headers=headers, text="Sensitive provider message")
    result.json.return_value = body
    return result


def created():
    return response(201, **{"x-restli-id": POST})


@pytest.fixture
def api(monkeypatch):
    context = SimpleNamespace(
        official_client=SimpleNamespace(
            is_authenticated=True, _access_token="fixture", scopes=["w_member_social"]
        )
    )
    session = Mock()
    session.get.return_value = response(200, body={"sub": "account"})
    session.post.return_value = created()
    session.put.return_value = response(200)
    session.delete.return_value = response(204)
    monkeypatch.setattr(server, "get_context", lambda: context)
    monkeypatch.setattr(scheduler, "_draft_manager", scheduler.ContentDraftManager())
    monkeypatch.setattr(posts_client.requests, "Session", lambda: session)
    return session


async def test_default_review_never_accesses_an_account_or_uploads(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "get_context", lambda: pytest.fail("No account needed"))
    image, video, document = tmp_path / "art.png", tmp_path / "movie.mp4", tmp_path / "my_file.pdf"
    image.write_bytes(PNG)
    video.write_bytes(MP4)
    document.write_bytes(b"%PDF-1.4")
    reviews = [
        await server.create_post("Hello", "connections"),
        await server.create_image_post("Image", str(image), alt_text="Alternative"),
        await server.create_video_post("Video", str(video)),
        await server.create_document_post("PDF", str(document)),
        await server.create_poll("Question?", "Yes, No"),
        await server.edit_post(POST, "Edit"),
        await server.delete_post(POST),
    ]
    for result in reviews:
        assert result["success"] is False and "preview" in result
    assert [r["confirmation_required"] for r in reviews] == [
        *(["confirm_publish"] * 5),
        "confirm_edit",
        "confirm_delete",
    ]
    assert reviews[0]["preview"]["visibility"] == "CONNECTIONS"
    assert reviews[1]["preview"]["attachment"] == {"path": str(image), "alt_text": "Alternative"}
    assert reviews[3]["preview"]["attachment"]["title"] == "my file"
    assert reviews[4]["preview"]["options"] == ["Yes", "No"]
    assert reviews[5]["preview"]["post_urn"] == reviews[6]["preview"]["post_urn"] == POST


async def test_fastmcp_draft_review_rejects_stale_content_and_repeat_publication(api):
    app = FastMCP("Draft review")
    for tool in await server.mcp.list_tools():
        if tool.name in {"create_draft", "update_draft", "get_draft", "publish_draft"}:
            app.add_tool(tool)
    async with Client(app) as client:

        async def call(name, **kwargs):
            return (await client.call_tool(name, kwargs)).data

        saved = await call("create_draft", content="First draft", title="Private", tags="project")
        draft_id = saved["draft"]["draft_id"]
        args = {"draft_id": draft_id, "visibility": "CONNECTIONS"}
        preview = (await call("publish_draft", **args))["preview"]
        assert preview["text"] == "First draft"
        invalid = await client.call_tool(
            "publish_draft",
            {**args, "confirm_publish": "true", "expected_content": preview["text"]},
            raise_on_error=False,
        )
        assert invalid.is_error
        assert (await call("get_draft", draft_id=draft_id))["draft"]["status"] == "draft"
        await call("update_draft", draft_id=draft_id, content="Ready (now) #Project")
        args.update(confirm_publish=True, expected_content=preview["text"])
        stale = await call("publish_draft", **args)
        assert not stale["success"] and "changed" in stale["error"]
        assert not api.mock_calls
        args.update(expected_content=stale["preview"]["text"])
        published = await call("publish_draft", **args)
        assert published["post"]["post_urn"] == POST
        record = (await call("get_draft", draft_id=draft_id))["draft"]
        assert record["status"] == "published" and record["post_urn"] == POST
        assert not (await call("publish_draft", **args))["success"]
        assert not (await call("update_draft", draft_id=draft_id, content="Other"))["success"]

    api.post.assert_called_once()
    assert api.post.call_args.args[0] == "https://api.linkedin.com/rest/posts"
    request = api.post.call_args.kwargs
    assert request["allow_redirects"] is False and request["timeout"] > 0
    assert request["headers"]["Authorization"] == "Bearer fixture"
    assert request["json"] == {
        "author": "urn:li:person:account",
        "commentary": r"Ready \(now\) #Project",
        "visibility": "CONNECTIONS",
        "lifecycleState": "PUBLISHED",
        "distribution": {
            "feedDistribution": "MAIN_FEED",
            "targetEntities": [],
            "thirdPartyDistributionChannels": [],
        },
        "isReshareDisabledByAuthor": False,
    }


async def test_rejected_draft_remains_editable_but_uncertain_send_cannot_be_retried(api):
    draft = (await server.create_draft("Reviewed"))["draft"]
    args = {"draft_id": draft["draft_id"], "confirm_publish": True, "expected_content": "Reviewed"}
    api.post.side_effect = [response(403), requests.Timeout("sensitive token")]
    rejected = await server.publish_draft(**args)
    assert rejected["delivery"] == "rejected" and draft["status"] == "draft"
    uncertain = await server.publish_draft(**args)
    assert uncertain["delivery"] == "unconfirmed" and draft["status"] == "unconfirmed"
    assert "sensitive" not in str((rejected, uncertain)).lower()
    assert not (await server.publish_draft(**args))["success"]
    assert api.post.call_count == 2


async def test_draft_is_reserved_before_any_network_io(api):
    draft = (await server.create_draft("Approved"))["draft"]
    draft_id = draft["draft_id"]
    results = await asyncio.gather(
        *(
            server.publish_draft(draft_id, confirm_publish=True, expected_content="Approved")
            for _ in range(2)
        )
    )
    assert sum(r["success"] for r in results) == 1
    api.post.assert_called_once()


@pytest.mark.parametrize(
    "status,urn", [(201, None), (201, "urn:li:activity:1"), (200, POST), (500, None)]
)
async def test_missing_or_inconsistent_creation_receipt_is_unconfirmed(api, status, urn):
    api.post.return_value = response(status, **{"x-restli-id": urn})
    result = await server.create_post("Approved", confirm_publish=True)
    assert not result["success"] and result["delivery"] == "unconfirmed"
    api.post.assert_called_once()


async def test_writes_reject_missing_scope_expired_tokens_and_unverified_member(api):
    client = server.get_context().official_client
    client.scopes = ["w_member_social_feed"]
    assert (
        "w_member_social" in (await server.create_post("Approved", confirm_publish=True))["error"]
    )
    client.scopes = ["w_member_social"]
    client.is_authenticated = False
    assert not (await server.create_post("Approved", confirm_publish=True))["success"]
    assert not api.mock_calls
    client.is_authenticated = True
    api.get.return_value = response(200, body={"sub": "malformed member"})
    assert not (await server.create_post("Approved", confirm_publish=True))["success"]
    api.post.assert_not_called()


async def test_invalid_request_never_changes_audience_truncates_or_drops_attachment(api, tmp_path):
    image = tmp_path / "wrong.jpg"
    image.write_bytes(b"not an image")
    results = [
        await server.create_post(" ", confirm_publish=True),
        await server.create_post("a" * 3001, confirm_publish=True),
        await server.create_post("Text", "LOGGED_IN", confirm_publish=True),
        await server.create_image_post("Image", str(image), confirm_publish=True),
        await server.create_image_post("Image", "data:image/png;base64,AAAA", confirm_publish=True),
        await server.create_video_post(
            "Video", "https://example.com/movie.mp4", confirm_publish=True
        ),
        await server.create_document_post("Doc", "/missing/document.pdf", confirm_publish=True),
        await server.create_poll("Q", ["a", "b" * 31], confirm_publish=True),
        await server.create_poll("Q", "a,,b", confirm_publish=True),
        await server.create_poll("Q", "a,b", duration_days=5, confirm_publish=True),
        await server.edit_post(POST, "Text", image_path=str(image), confirm_edit=True),
        await server.delete_post("urn:li:activity:1", confirm_delete=True),
    ]
    assert all(not r["success"] and "preview" not in r for r in results)
    assert not api.mock_calls


async def test_poll_keeps_punctuation_and_uses_documented_duration(api):
    result = await server.create_poll("Question?", ["Yes, always", "No"], 14, confirm_publish=True)
    assert result["poll"]["post_urn"] == POST
    assert api.post.call_args.kwargs["json"]["content"] == {
        "poll": {
            "question": "Question?",
            "options": [{"text": "Yes, always"}, {"text": "No"}],
            "settings": {"duration": "FOURTEEN_DAYS"},
        }
    }


async def test_edit_and_delete_send_only_documented_request(api):
    api.post.return_value = response(204)
    assert (await server.edit_post(POST, "New (text)", confirm_edit=True))["success"]
    request = api.post.call_args
    assert request.args[0].endswith("/rest/posts/urn%3Ali%3Ashare%3A1234")
    assert request.kwargs["headers"]["X-RestLi-Method"] == "PARTIAL_UPDATE"
    assert request.kwargs["json"] == {"patch": {"$set": {"commentary": r"New \(text\)"}}}
    assert (await server.delete_post(POST, confirm_delete=True))["success"]
    assert api.delete.call_args.args == request.args
    assert api.delete.call_args.kwargs["allow_redirects"] is False


async def test_base64_preview_hides_payload_and_approved_image_includes_alt_text(api):
    source = "data:image/png;base64," + base64.b64encode(PNG).decode()
    preview = await server.create_image_post("Post", source)
    assert preview["preview"]["attachment"]["size_bytes"] == len(PNG)
    assert source not in str(preview) and not api.mock_calls
    asset = "urn:li:image:abc"
    api.post.side_effect = [
        response(200, body={"value": {"image": asset, "uploadUrl": UPLOAD}}),
        created(),
    ]
    result = await server.create_image_post("Post", source, "Description", confirm_publish=True)
    assert result["post"]["image_urn"] == asset
    assert api.post.call_args.kwargs["json"]["content"]["media"] == {
        "id": asset,
        "altText": "Description",
    }
    assert api.put.call_args.kwargs["allow_redirects"] is False
    assert api.put.call_args.kwargs["data"].closed


@pytest.mark.parametrize(
    "target",
    [
        "https://www.linkedin.com.evil.invalid/up",
        "http://www.linkedin.com/up",
        "https://example.com@www.linkedin.com/up",
    ],
)
async def test_upload_url_must_be_trusted_before_sending_bearer_or_file(api, tmp_path, target):
    path = tmp_path / "file.pdf"
    path.write_bytes(b"%PDF-1.4")
    api.post.return_value = response(
        200, body={"value": {"document": "urn:li:document:doc", "uploadUrl": target}}
    )
    result = await server.create_document_post("Post", str(path), confirm_publish=True)
    assert not result["success"]
    api.put.assert_not_called()
    api.post.assert_called_once()


@pytest.mark.parametrize("has_etag,finalized", [(False, False), (True, False), (True, True)])
async def test_video_requires_complete_ranges_real_etags_and_successful_finalization(
    api, tmp_path, has_etag, finalized
):
    path = tmp_path / "movie.mp4"
    path.write_bytes(MP4)
    init = {
        "video": "urn:li:video:abc",
        "uploadToken": "",
        "uploadInstructions": [
            {"firstByte": 0, "lastByte": 39999, "uploadUrl": UPLOAD},
            {"firstByte": 40000, "lastByte": 4194303, "uploadUrl": UPLOAD},
        ],
    }
    api.post.side_effect = [
        response(200, body={"value": init}),
        response(200 if finalized else 500),
        created(),
    ]
    api.put.side_effect = [
        response(200, ETag='"first"'),
        response(200, ETag="second" if has_etag else ""),
    ]
    result = await server.create_video_post("Post", str(path), confirm_publish=True)
    assert result["success"] is finalized
    assert [c.kwargs["data"] for c in api.put.call_args_list] == [MP4[:40000], MP4[40000:]]
    assert api.post.call_count == 1 + has_etag + finalized
    if has_etag:
        assert api.post.call_args_list[1].kwargs["json"]["finalizeUploadRequest"][
            "uploadedPartIds"
        ] == ["first", "second"]
    if finalized:
        assert api.post.call_args.kwargs["json"]["content"]["media"]["id"] == init["video"]
