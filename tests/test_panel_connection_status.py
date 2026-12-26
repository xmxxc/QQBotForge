"""Exercise the shipped panel and a local /api/bots fixture. No QQ credentials."""
import os
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from web.response import ok
from web.setup import _connection_script, _make_spa_handler

DIST = Path(__file__).resolve().parents[1] / 'web' / 'dist'


def panel():
    app = web.Application()
    app.router.add_get('/web/connection-status.js', _connection_script)
    app.router.add_get('/web/{path:.*}', _make_spa_handler(str(DIST)))
    return app


async def test_index_and_history_routes_load_extension_without_changing_dist():
    original = (DIST / 'index.html').read_bytes()
    async with TestClient(TestServer(panel())) as client:
        for path in ('/web/', '/web/index.html', '/web/dashboard'):
            response = await client.get(path)
            assert (await response.text()).count('/web/connection-status.js') == 1
        script = await client.get('/web/connection-status.js')
        assert script.content_type == 'text/javascript'
        assert '/api/bots' in await script.text()
    assert (DIST / 'index.html').read_bytes() == original


@pytest.mark.e2e
@pytest.mark.parametrize('single', [False, True])
async def test_real_panel_bot_status_and_refresh(single):
    pw = pytest.importorskip('playwright.async_api')
    executable = os.getenv('PANEL_CHROME') or os.getenv('NINJA3_CHROME')
    if not executable:
        pytest.skip('set PANEL_CHROME to a Chromium executable')
    bots = [
        dict(appid='101', name='同名', enabled=True, connected=False, connection_type='WebSocket', connection_status='断线重连中'),
        dict(appid='102', name='同名', enabled=True, connected=False, connection_type='Webhook', connection_status='等待接收中'),
        dict(appid='103', name='关闭', enabled=False, connected=False, connection_type='-', connection_status='未连接'),
    ]
    if single:
        bots = bots[:1]

    unavailable = False

    async def api(request):
        if unavailable and request.path == '/api/bots':
            raise web.HTTPServiceUnavailable
        return ok({'bots': bots} if request.path == '/api/bots' else {})

    app = panel()
    app.router.add_route('*', '/api/{path:.*}', api)
    async with TestServer(app, host='127.0.0.1') as server, pw.async_playwright() as driver:
        browser = await driver.chromium.launch(executable_path=executable, headless=True)
        try:
            page = await browser.new_page()
            base = str(server.make_url('/'))
            await page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(base) else route.abort())
            await page.goto(base + 'web/')
            selector = page.locator('.topbar .bot-selector')
            dot = selector.locator('.ws-dot')
            if not single:
                await pw.expect(dot).to_have_attribute('title', '多种状态')
                await selector.click()
                items = page.locator('.bot-switch-item')
                for index, label in enumerate(['多种状态', '断线重连中', '等待接收中', '已关闭']):
                    await pw.expect(items.nth(index).locator('.ws-dot')).to_have_attribute('title', label)
                await items.nth(2).click()
                await pw.expect(dot).to_have_attribute('title', '等待接收中')
                await items.nth(1).click()
            await pw.expect(dot).to_have_attribute('title', '断线重连中')
            # Open a detail card for the selected bot using the panel's own controls.
            if single:
                await page.locator('.topbar-left [title="详情"]').click()
            else:
                await items.nth(1).locator('[title="详情"]').click()
            detail = page.locator('.bd-info .n-tag').first
            await pw.expect(detail).to_have_text('断线重连中')
            for state in ('已连接', '未连接'):
                bots[0].update(connection_status=state, connected=state == '已连接')
                await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                await pw.expect(detail).to_have_text(state)
                await pw.expect(dot).to_have_attribute('aria-label', state)
            unavailable = True
            await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            await pw.expect(detail).to_have_text('状态未知')
            await pw.expect(dot).to_have_attribute('title', '状态未知')
        finally:
            await browser.close()
