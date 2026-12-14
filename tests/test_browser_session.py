"""Exercise browser session boundaries with an in-memory Playwright stand-in."""

import json
import stat
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from linkedin_mcp.core.exceptions import BrowserAutomationError, LinkedInAuthError
from linkedin_mcp.services.linkedin import headless_scraper as browser

FEED = "https://www.linkedin.com/feed/"


@pytest.fixture(autouse=True)
def driver(monkeypatch, tmp_path):
    monkeypatch.setattr(
        browser.HeadlessLinkedInScraper, "DEFAULT_SESSION_DIR", tmp_path / "session"
    )
    page = SimpleNamespace(
        url=FEED,
        goto=AsyncMock(return_value=SimpleNamespace(ok=True)),
        wait_for_url=AsyncMock(),
        evaluate=AsyncMock(return_value={"status": 200, "ok": True, "data": {"sample": True}}),
    )
    context = SimpleNamespace(
        new_page=AsyncMock(return_value=page),
        storage_state=AsyncMock(return_value={"cookies": [], "origins": []}),
        close=AsyncMock(),
    )
    chromium = SimpleNamespace(new_context=AsyncMock(return_value=context), close=AsyncMock())
    launch = AsyncMock(return_value=chromium)
    runtime = SimpleNamespace(chromium=SimpleNamespace(launch=launch), stop=AsyncMock())
    start = AsyncMock(return_value=runtime)
    monkeypatch.setattr(
        browser, "async_playwright", Mock(return_value=SimpleNamespace(start=start))
    )
    return SimpleNamespace(
        page=page, context=context, chromium=chromium, launch=launch, runtime=runtime, start=start
    )


@pytest.fixture
def saved():
    scraper = browser.HeadlessLinkedInScraper()
    scraper.session_dir.mkdir()
    scraper.session_path.write_text('{"cookies":[],"origins":[]}')
    return scraper


async def test_no_login_window_or_network_for_missing_session(driver):
    scraper = browser.HeadlessLinkedInScraper()
    with pytest.raises(LinkedInAuthError, match="linkedin-mcp-auth browser"):
        await scraper.api_fetch("/voyager/api/me")
    driver.start.assert_not_awaited()
    assert not scraper.session_dir.exists()


async def test_explicit_sign_in_saves_private_state_without_reusing_other_logins(driver, saved):
    scraper = browser.HeadlessLinkedInScraper(interactive=True)
    assert await scraper.ensure_authenticated()
    driver.launch.assert_awaited_once_with(headless=False)
    assert driver.chromium.new_context.await_args.kwargs["storage_state"] is None
    assert driver.page.wait_for_url.await_args.args[0](FEED)
    assert scraper.session_path == saved.session_path
    assert json.loads(scraper.session_path.read_text()) == driver.context.storage_state.return_value
    assert stat.S_IMODE(scraper.session_path.stat().st_mode) == 0o600
    await scraper.close()
    driver.context.storage_state.assert_awaited_once()


async def test_monitor_uses_only_saved_state_and_never_persists_changes(driver, saved):
    assert await saved.api_fetch("/voyager/api/me") == {"sample": True}
    driver.launch.assert_awaited_once_with(headless=True)
    assert driver.chromium.new_context.await_args.kwargs["storage_state"] == str(saved.session_path)
    request = driver.page.evaluate.await_args.args[1]
    assert request["method"] == "GET"
    assert request["url"] == "https://www.linkedin.com/voyager/api/me"
    await saved.close()
    driver.context.storage_state.assert_not_awaited()
    driver.context.close.assert_awaited_once()
    driver.chromium.close.assert_awaited_once()
    driver.runtime.stop.assert_awaited_once()


async def test_other_browser_clients_can_avoid_messaging_profile(driver, saved):
    scraper = browser.HeadlessLinkedInScraper(persist_session=False)
    await scraper.initialize()
    assert driver.chromium.new_context.await_args.kwargs["storage_state"] is None
    await scraper.close()
    driver.context.storage_state.assert_not_awaited()
    assert saved.session_path.is_file()


@pytest.mark.parametrize(
    "target",
    [
        "https://www.linkedin.com/login",
        "https://www.linkedin.com/checkpoint/challenge",
        "https://www.linkedin.com/authwall?next=/feed/",
        "https://www.linkedin.com.example.org/feed/",
        "https://other@www.linkedin.com/feed/",
        "https://www.linkedin.com:8080/feed/",
        "http://www.linkedin.com/feed/",
    ],
)
async def test_sign_in_walls_never_trigger_automatic_login_or_replace_saved_session(
    driver, saved, target
):
    before = saved.session_path.read_bytes()
    driver.page.url = target
    with pytest.raises(LinkedInAuthError):
        await saved.api_fetch("/voyager/api/me")
    await saved.close()
    driver.launch.assert_awaited_once_with(headless=True)
    driver.page.evaluate.assert_not_awaited()
    assert saved.session_path.read_bytes() == before


async def test_failed_browser_start_releases_playwright(driver, saved):
    driver.chromium.new_context.side_effect = RuntimeError("could not load saved state")
    with pytest.raises(RuntimeError):
        await saved.initialize()
    driver.chromium.close.assert_awaited_once()
    driver.runtime.stop.assert_awaited_once()
    assert not saved._initialized


async def test_incomplete_new_session_preserves_existing_state_and_removes_tempfile(driver, saved):
    before = saved.session_path.read_bytes()
    driver.context.storage_state.return_value = {"invalid": object()}
    with pytest.raises(TypeError):
        await browser.save_storage_state(driver.context, saved.session_path)
    assert saved.session_path.read_bytes() == before
    assert list(saved.session_dir.iterdir()) == [saved.session_path]


@pytest.mark.parametrize("status", [0, 401, 403, 429, 500])
async def test_unconfirmed_post_is_not_replayed_or_reflected(driver, saved, status):
    driver.page.evaluate.return_value = {
        "status": status,
        "ok": False,
        "error": "private-error",
        "data": "private-response",
    }
    expected = LinkedInAuthError if status == 401 else BrowserAutomationError
    with pytest.raises(expected) as failure:
        await saved.api_fetch(
            "/voyager/api/private-url", method="POST", body={"text": "private-message"}
        )
    driver.page.evaluate.assert_awaited_once()
    assert "private" not in str(failure.value)
    await saved.close()


async def test_browser_fetch_rejects_foreign_page_or_destination(driver, saved):
    assert await saved.ensure_authenticated()
    with pytest.raises(BrowserAutomationError):
        await saved.api_fetch("https://www.linkedin.com.example.org/")
    driver.page.url = "https://example.org/"
    with pytest.raises(BrowserAutomationError):
        await saved.api_fetch("/voyager/api/me")
    driver.page.evaluate.assert_not_awaited()
    await saved.close()


@pytest.mark.parametrize(
    "result",
    [
        None,
        "private-response",
        {"ok": True, "status": 200, "data": {"_raw": "private-html"}},
        {"ok": True, "status": 200, "data": "private-response"},
        {"ok": True, "status": 200, "data": None},
        {"ok": True, "status": 200},
        RuntimeError("private-page-details"),
    ],
)
async def test_malformed_or_failed_response_is_sanitized_and_not_retried(driver, saved, result):
    if isinstance(result, Exception):
        driver.page.evaluate.side_effect = result
    else:
        driver.page.evaluate.return_value = result
    with pytest.raises(BrowserAutomationError) as failure:
        await saved.api_fetch("/voyager/api/me")
    assert "private" not in str(failure.value)
    driver.page.evaluate.assert_awaited_once()
    await saved.close()
