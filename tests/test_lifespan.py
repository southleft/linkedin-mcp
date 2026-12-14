"""Check shutdown and partial startup without touching live services or browser state."""

import asyncio
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import playwright.async_api
import pytest
from anyio import CancelScope

from linkedin_mcp.core.context import AppContext, get_context
from linkedin_mcp.services import browser

lifecycle = import_module("linkedin_mcp.core.lifespan")


@pytest.fixture
def resources(tmp_path, monkeypatch):
    config = SimpleNamespace(
        features=SimpleNamespace(browser_fallback=True, messaging_enabled=True),
        browser=SimpleNamespace(
            user_data_dir=tmp_path,
            headless=True,
            slowmo=0,
            viewport_width=1280,
            viewport_height=800,
        ),
        logging=None,
        server=SimpleNamespace(version="test", transport="stdio"),
    )
    monkeypatch.setattr(lifecycle, "get_settings", lambda: config)
    monkeypatch.setattr(lifecycle, "configure_logging", Mock())
    for name in (
        "init_official_client",
        "init_linkedin_client",
        "init_pnd_client",
        "init_fresh_data_client",
        "init_database",
        "init_scheduler",
        "init_data_provider",
    ):
        monkeypatch.setattr(lifecycle, name, AsyncMock(return_value=None))

    monkeypatch.setattr(browser, "_browser_automation", None)
    page, context, chromium, driver = AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
    context.new_page.return_value = page
    context.storage_state.return_value = {"cookies": [], "origins": []}
    chromium.new_context.return_value = context
    driver.chromium.launch.return_value = chromium
    start = AsyncMock(return_value=driver)
    monkeypatch.setattr(
        playwright.async_api, "async_playwright", Mock(return_value=SimpleNamespace(start=start))
    )
    return SimpleNamespace(
        config=config, page=page, context=context, chromium=chromium, driver=driver, start=start
    )


async def test_lifespan_awaits_driver_after_page_context_and_browser(resources, tmp_path):
    order = []

    def finish(name):
        async def close():
            await asyncio.sleep(0)
            order.append(name)

        return close

    resources.page.close.side_effect = finish("page")
    resources.context.close.side_effect = finish("context")
    resources.chromium.close.side_effect = finish("browser")
    resources.driver.stop.side_effect = finish("driver")

    async with lifecycle.lifespan(None) as ctx:
        assert get_context() is ctx
        assert ctx.has_browser
        assert browser.get_browser_automation() is ctx.browser_automation
        assert ctx.browser_automation.is_available
        assert not order

    assert order == ["page", "context", "browser", "driver"]
    assert (tmp_path / "state.json").is_file()
    assert browser.get_browser_automation() is None
    assert not ctx.has_browser and ctx.playwright is None
    with pytest.raises(RuntimeError):
        get_context()


@pytest.mark.parametrize("stage", ["launch", "context", "page"])
async def test_partial_startup_does_not_replace_saved_state_or_leak_driver(
    resources, tmp_path, stage
):
    path = tmp_path / "state.json"
    path.write_text('{"old": true}')
    failed = {
        "launch": resources.driver.chromium.launch,
        "context": resources.chromium.new_context,
        "page": resources.page.set_viewport_size,
    }
    failed[stage].side_effect = RuntimeError("startup failed")
    async with lifecycle.lifespan(None) as ctx:
        assert not ctx.has_browser and ctx.playwright is None
        assert browser.get_browser_automation() is None
        resources.driver.stop.assert_awaited_once()
    resources.driver.stop.assert_awaited_once()
    assert resources.chromium.close.await_count == int(stage != "launch")
    assert resources.context.close.await_count == int(stage == "page")
    assert resources.page.close.await_count == int(stage == "page")
    resources.context.storage_state.assert_not_awaited()
    assert path.read_text() == '{"old": true}'


async def test_cleanup_survives_cancelled_host_and_individual_shutdown_failures(resources):
    resources.context.storage_state.side_effect = OSError("save failed")
    resources.page.close.side_effect = RuntimeError("page disappeared")
    resources.chromium.close.side_effect = RuntimeError("browser disconnected")
    with CancelScope() as scope:
        async with lifecycle.lifespan(None) as ctx:
            scope.cancel()
    assert browser.get_browser_automation() is None
    assert not ctx.has_browser and ctx.playwright is None
    resources.context.close.assert_awaited_once()
    resources.driver.stop.assert_awaited_once()


async def test_cancelled_startup_releases_partial_resources(resources):
    ctx = AppContext(settings=resources.config)
    resources.chromium.new_context.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await lifecycle.init_browser(ctx)
    resources.chromium.close.assert_awaited_once()
    resources.driver.stop.assert_awaited_once()
    assert ctx.playwright is None and not ctx.has_browser


async def test_messaging_error_is_preserved_even_if_close_fails(resources):
    client = AsyncMock()
    client.close.side_effect = RuntimeError("cleanup failed")
    ctx = AppContext(settings=resources.config, messaging_client=client)
    with pytest.raises(ValueError, match="original failure"):
        async with ctx.messaging():
            raise ValueError("original failure")
    client.close.assert_awaited_once()
    assert ctx.messaging_client is None
    await lifecycle.shutdown_services(ctx)
    with pytest.raises(RuntimeError, match="shutting down"):
        async with ctx.messaging():
            pytest.fail("A new browser must not start during shutdown")
