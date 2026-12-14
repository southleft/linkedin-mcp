"""Offline transport fixtures for inbox reads, identity matching and one-shot replies."""

from asyncio import Future
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import unquote

import pytest

from linkedin_mcp.core.exceptions import LinkedInAPIError, LinkedInAuthError, LinkedInRateLimitError
from linkedin_mcp.services.linkedin.client import LinkedInClient

ME = "urn:li:fsd_profile:ACo_own"
CONTACT = "urn:li:fsd_profile:ACo_contact"
THREAD = f"urn:li:msg_conversation:({ME},2-A_B-C=)"
THREAD_URL = "https://www.linkedin.com/messaging/thread/2-A_B-C=/"
IDENTITY = {"data": {"*miniProfile": "urn:li:fs_miniProfile:ACo_own"}}


def person(urn=CONTACT, slug="alex"):
    return {
        "hostIdentityUrn": urn,
        "participantType": {
            "member": {
                "firstName": {"text": "Alex"},
                "lastName": "Smith",
                "profileUrl": f"https://www.linkedin.com/in/{slug}/?locale=en_US",
            },
        },
    }


def message(at, sender=CONTACT, text="Can we book a call?"):
    return {
        "entityUrn": f"urn:li:msg_message:{at}",
        "sender": person(sender),
        "body": {"text": text},
        "deliveredAt": at,
    }


def conversation(**overrides):
    return {
        "entityUrn": THREAD,
        "conversationParticipants": [person(ME, "owner"), person()],
        "groupChat": False,
        "messages": {"elements": [message(100, ME, "Hi"), message("200")]},
        "unreadCount": 1,
        **overrides,
    }


def inbox(*threads):
    return {"data": {"messengerConversationsBySyncToken": {"elements": list(threads)}}}


def browser(*responses):
    page = MagicMock(url=THREAD_URL)
    page.goto = AsyncMock(return_value=SimpleNamespace(ok=True))
    scraper = SimpleNamespace(_page=page, api_fetch=AsyncMock(side_effect=responses))
    return LinkedInClient(headless_scraper=scraper), scraper


async def test_browser_only_inbox_is_read_only_and_recognizes_last_sender():
    client, scraper = browser(IDENTITY, inbox(conversation(), conversation()))
    client._client = MagicMock()
    threads = await client.get_conversations(limit=1)
    assert len(threads) == 1
    thread = threads[0]
    assert thread["mailbox_urn"] == ME
    assert thread["thread_url"] == THREAD_URL
    assert thread["title"] == "Alex Smith"
    assert thread["participants"][0]["is_self"] is True
    assert thread["participants"][1]["profile_urn"] == CONTACT
    assert thread["last_message_direction"] == "inbound"
    assert thread["last_message"]["sender_profile_urn"] == CONTACT
    assert thread["last_message"]["message_id"] == "urn:li:msg_message:200"
    assert thread["last_message_preview"] == "Can we book a call?"
    assert thread["last_activity_at"] == 200
    assert not thread["is_read"]
    assert len(scraper.api_fetch.await_args_list) == 2
    assert f"mailboxUrn:{ME}" in unquote(scraper.api_fetch.await_args.args[0])
    assert all("method" not in call.kwargs for call in scraper.api_fetch.await_args_list)
    scraper._page.goto.assert_not_awaited()
    client._client.get_user_profile.assert_not_called()


async def test_null_and_non_member_participants_are_safe_and_direction_is_unknown():
    thread = conversation(
        conversationParticipants=[None, {"participantType": None}, person(None)],
        messages={"elements": [None, {"sender": None, "body": None}]},
        descriptionText={"text": "Attachment"},
        unreadCount=None,
        read=False,
    )
    thread["conversationParticipants"][-1]["participantType"]["member"]["firstName"] = None
    client, _ = browser(IDENTITY, inbox(thread))
    [result] = await client.search_conversations("attachment")
    assert result["title"] == "Smith"
    assert result["last_message_preview"] == "Attachment"
    assert result["last_message_direction"] == "unknown"
    assert result["last_message"]["is_from_me"] is None
    assert result["last_message"]["body"] == ""
    assert result["is_read"] is False


@pytest.mark.parametrize(
    "response",
    [
        {"_raw": "Sign in"},
        {"data": None},
        {"data": {"differentSchema": {}}},
        {"data": {"messengerConversationsBySyncToken": {"elements": None}}},
        {**inbox(), "errors": [{"message": "private upstream failure"}]},
        inbox(None),
        inbox({"title": "no ID"}),
    ],
)
async def test_unknown_response_is_not_an_empty_inbox(response):
    client, _ = browser(IDENTITY, response)
    with pytest.raises(LinkedInAPIError) as exc:
        await client.get_conversations()
    assert "private" not in str(exc.value)


async def test_valid_empty_inbox():
    client, _ = browser(IDENTITY, inbox())
    assert await client.get_conversations() == []


async def test_thread_paging_orders_latest_first_honors_limit_and_excludes_cursor():
    client, scraper = browser(
        IDENTITY,
        {
            "data": {
                "messengerMessagesBySyncToken": {
                    "elements": [
                        message(100),
                        message(300, ME),
                        message(200),
                    ]
                }
            }
        },
        {"data": {"messengerMessagesByConversation": {"elements": [message(200), message(100)]}}},
    )
    first = await client.get_conversation(THREAD, count=2)
    assert [m["direction"] for m in first["messages"]] == ["outbound", "inbound"]
    assert first["message_count"] == 2
    assert first["oldest_timestamp"] == 200
    assert first["has_more"] is True
    older = await client.get_conversation(THREAD, before_timestamp=first["oldest_timestamp"])
    assert [m["delivered_at"] for m in older["messages"]] == [100]
    assert older["has_more"] is False
    assert "deliveredAt:200" in scraper.api_fetch.await_args.args[0]


async def test_ambiguous_mailbox_does_not_pick_first_profile():
    client, scraper = browser({"included": [{"entityUrn": ME}, {"entityUrn": CONTACT}]})
    with pytest.raises(LinkedInAuthError):
        await client.get_conversations()
    scraper.api_fetch.assert_awaited_once()


async def test_invalid_page_and_thread_never_reach_browser():
    client, scraper = browser()
    with pytest.raises(ValueError):
        await client.get_conversations(limit=0)
    with pytest.raises(ValueError):
        await client.get_conversation(THREAD, count=-1)
    with pytest.raises(ValueError):
        await client.get_conversation(THREAD + ",otherKey:injected")
    scraper.api_fetch.assert_not_awaited()


@pytest.mark.parametrize(
    ("recipient", "page"),
    [
        ("Alex Smith", inbox(conversation())),
        ("ale", inbox(conversation())),
        ("alex", inbox(conversation(groupChat=True))),
        ("alex", inbox(conversation(groupChat=None))),
        ("alex", inbox(conversation(), conversation())),
        ("alex", inbox(conversation(conversationParticipants=[person(), person(None)]))),
        ("alex", inbox()),
        ("owner", inbox(conversation())),
    ],
)
async def test_send_refuses_unverified_or_ambiguous_target(recipient, page):
    client, scraper = browser(IDENTITY, page)
    reply = await client.send_message_headless("Hi", recipients=[recipient])
    assert not reply["success"]
    assert scraper.api_fetch.await_count == 2
    scraper._page.goto.assert_not_awaited()


async def test_send_refuses_wrong_mailbox_multiple_recipients_and_redirects():
    client, scraper = browser(IDENTITY, IDENTITY)
    for arguments in [
        {"recipients": ["alex", "someone"]},
        {"recipients": ["alex"], "conversation_id": THREAD},
        {"conversation_id": "invalid"},
        {"conversation_id": THREAD.replace(ME, CONTACT)},
    ]:
        reply = await client.send_message_headless("Hi", **arguments)
        assert not reply["success"]
    scraper._page.goto.assert_not_awaited()
    scraper._page.url = "https://www.linkedin.com/login/"
    assert not (await client.send_message_headless("Hi", conversation_id=THREAD))["success"]
    assert all("method" not in call.kwargs for call in scraper.api_fetch.await_args_list)


@pytest.mark.parametrize("target", ["Alex", CONTACT])
async def test_verified_recipient_routes_once_to_exact_thread(target):
    receipt = {"value": {"entityUrn": "urn:li:msg_message:sent", "conversationUrn": THREAD}}
    client, scraper = browser(IDENTITY, inbox(conversation()), receipt)
    result = await client.send_message([target], "Hello")
    assert result["success"] is True
    assert result["message_id"] == receipt["value"]["entityUrn"]
    assert scraper.api_fetch.await_count == 3
    sent = scraper.api_fetch.await_args.kwargs
    assert sent["method"] == "POST"
    assert sent["body"]["message"]["conversationUrn"] == THREAD
    assert sent["body"]["mailboxUrn"] == ME
    assert sent["body"]["message"]["body"]["text"] == "Hello"


@pytest.mark.parametrize("response", [TimeoutError(), {"_raw": "Sign in"}, {}, {"errors": [{}]}])
async def test_missing_receipt_does_not_retry_or_claim_success(response):
    client, scraper = browser(IDENTITY, inbox(conversation()), response)
    result = await client.send_message_headless("Hello", recipients=["alex"])
    assert not result["success"]
    assert result["delivery_status"] == "unknown"
    assert scraper.api_fetch.await_count == 3
    scraper._page.goto.assert_awaited_once()


async def test_invalid_image_refused_before_any_network_request(tmp_path):
    image = tmp_path / "private.png"
    image.write_bytes(b"private non-image data")
    client, scraper = browser()
    result = await client.send_message_headless("Hi", conversation_id=THREAD, image_path=str(image))
    assert not result["success"]
    scraper.api_fetch.assert_not_awaited()


async def test_existing_thread_does_not_drop_attachment_or_send_to_multiple_forms(tmp_path):
    image = tmp_path / "example.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")
    client, scraper = browser(IDENTITY, inbox(conversation()))
    form = scraper._page.locator.return_value
    form.first.wait_for = AsyncMock()
    form.count = AsyncMock(return_value=2)
    result = await client.send_message_headless("Hi", recipients=["alex"], image_path=str(image))
    assert not result["success"]
    assert "composer" in result["error"]
    form.locator.return_value.set_input_files.assert_not_called()
    assert scraper.api_fetch.await_count == 2


async def test_close_does_not_export_keychain_credentials(tmp_path):
    path = tmp_path / "cookies.json"
    client = LinkedInClient(cookies={"li_at": "example"}, cookie_path=path)
    client._client = SimpleNamespace(client=SimpleNamespace(cookies={"li_at": "refreshed"}))
    await client.close()
    assert not path.exists()


@pytest.mark.parametrize(
    ("identity", "expected_id"),
    [
        ({"miniProfile": {"dashEntityUrn": ME, "publicIdentifier": "owner"}}, "owner"),
        (
            {
                **IDENTITY,
                "included": [
                    {"entityUrn": CONTACT, "publicIdentifier": "contact"},
                    {"entityUrn": ME, "publicIdentifier": "owner"},
                ],
            },
            "owner",
        ),
        ({**IDENTITY, "included": [{"entityUrn": CONTACT, "publicIdentifier": "other"}]}, None),
        ({**IDENTITY, "miniProfile": {"entityUrn": CONTACT, "publicIdentifier": "other"}}, None),
        ({"miniProfile": {"dashEntityUrn": ME, "publicIdentifier": "bad/slug"}}, None),
    ],
)
async def test_only_associate_public_id_of_the_authenticated_mailbox(identity, expected_id):
    client, _ = browser(identity)
    assert await client.get_mailbox_urn() == ME
    assert client.mailbox_public_id == expected_id


async def test_reject_forwarded_thread_id_of_another_account_before_fetching_messages():
    client, scraper = browser(IDENTITY)
    with pytest.raises(ValueError, match="different mailbox"):
        await client.get_conversation(THREAD.replace(ME, CONTACT))
    scraper.api_fetch.assert_awaited_once()


async def test_unexpected_mailbox_in_response_is_not_reported_or_cached():
    client, _ = browser(
        {"miniProfile": {"dashEntityUrn": ME, "publicIdentifier": "owner"}},
        inbox(conversation(entityUrn=THREAD.replace(ME, CONTACT))),
    )
    with pytest.raises(LinkedInAuthError, match="Unexpected mailbox"):
        await client.get_conversations()
    assert client.mailbox_public_id is None


async def test_compound_participant_does_not_confuse_sender_and_mailbox():
    sender = {"entityUrn": f"urn:li:msg_messagingParticipant:({ME},{CONTACT})"}
    thread = conversation(messages={"elements": [{**message(100), "sender": sender}]})
    client, _ = browser(IDENTITY, inbox(thread))
    [result] = await client.get_conversations()
    assert result["last_message_direction"] == "inbound"
    assert result["last_message"]["sender_profile_urn"] == CONTACT


async def test_warn_on_page_boundary_with_identical_timestamps():
    messages = [message(100), {**message(100), "entityUrn": "urn:li:msg_message:second"}]
    client, _ = browser(
        IDENTITY, {"data": {"messengerMessagesBySyncToken": {"elements": messages}}}
    )
    page = await client.get_conversation(THREAD, count=1)
    assert "Increase count" in page["pagination_warning"]


async def test_file_based_session_storage_remains_owner_only(tmp_path):
    path = tmp_path / "cookies.json"
    client = LinkedInClient(cookie_path=path)
    client._client = SimpleNamespace(client=SimpleNamespace(cookies={"li_at": "example"}))
    await client.close()
    assert path.is_file()
    assert path.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize(
    ("error", "expected"),
    [("429", LinkedInRateLimitError), ("401", LinkedInAuthError), ("timeout", LinkedInAPIError)],
)
async def test_browser_identity_failures_are_classified_without_private_data(error, expected):
    client, _ = browser(RuntimeError(f"{error} private-data"))
    with pytest.raises(expected) as exc:
        await client.get_mailbox_urn()
    assert "private-data" not in str(exc.value)


async def test_image_reply_checks_empty_composer_and_waits_for_message_receipt(tmp_path):
    image = tmp_path / "image.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")
    client, scraper = browser(IDENTITY)
    page = scraper._page
    form = page.locator.return_value
    form.first.wait_for = AsyncMock()
    form.count = AsyncMock(return_value=1)
    editor = MagicMock(count=AsyncMock(return_value=1), fill=AsyncMock())
    editor.inner_text = AsyncMock(side_effect=["", "Hello"])
    attachment = MagicMock(count=AsyncMock(return_value=1), set_input_files=AsyncMock())
    preview = MagicMock(count=AsyncMock(return_value=0))
    preview.first.wait_for = AsyncMock()
    preview.first.is_visible = AsyncMock(return_value=True)
    button = MagicMock(
        count=AsyncMock(return_value=1), click=AsyncMock(), is_enabled=AsyncMock(return_value=True)
    )
    form.locator.side_effect = [editor, attachment, preview, button]
    pending = Future()
    pending.set_result(
        SimpleNamespace(
            ok=True,
            json=AsyncMock(
                return_value={
                    "value": {"entityUrn": "urn:li:msg_message:sent", "conversationUrn": THREAD}
                }
            ),
        )
    )
    page.expect_response.return_value.__aenter__.return_value = SimpleNamespace(value=pending)
    result = await client.send_message_headless(
        "Hello", recipients=None, conversation_id=THREAD, image_path=str(image)
    )
    assert result["success"] and result["image_attached"]
    assert attachment.set_input_files.await_args.args[0]["buffer"] == image.read_bytes()
    editor.fill.assert_awaited_once_with("Hello")
    button.click.assert_awaited_once()
    scraper.api_fetch.assert_awaited_once()


async def test_legacy_comment_reader_accepts_only_activity_ids_and_rejects_error_sentinel():
    client = LinkedInClient()
    client._initialized = True
    read = MagicMock(side_effect=[[{"text": "Hello"}, {"text": "Extra"}], [{}]])
    client._client = SimpleNamespace(get_post_comments=read)
    result = await client.get_post_comments("urn:li:activity:123", limit=1)
    assert result == [{"text": "Hello"}]
    read.assert_called_once_with("123", comment_count=1)
    with pytest.raises(LinkedInAPIError):
        await client.get_post_comments("123")
    with pytest.raises(ValueError):
        await client.get_post_comments("urn:li:share:456")
    assert read.call_count == 2
