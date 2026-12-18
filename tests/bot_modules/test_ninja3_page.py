"""忍者必须死3 owner page: real DOM behaviour against the real plugin routes (fake data only)."""

import asyncio
import json
import os
import shutil
from functools import partial
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pytest
from account_host import account_host as account_host  # noqa: F401
from cryptography.fernet import Fernet
from test_access_control import access_host as access_host  # noqa: F401
from test_ninja3 import ninja as ninja  # noqa: F401
from test_ninja3_emergency import confirm_global, private_messages, wait_emergency
from test_ninja3_password_tasks import OLD, FakeCenter, task_info
from test_ninja3_password_tasks import changing as changing  # noqa: F401
from test_ninja3_password_tasks import forbid_game_network as forbid_game_network  # noqa: F401
from test_owner_menu import menu as menu  # noqa: F401
from test_owner_menu import press, rotation_accounts

from plugins.ninja3.password_protocol import verify_password
from plugins.ninja3.storage import ROTATION_COLLECTION

PAGE = Path(__file__).absolute().parents[2] / 'plugins/ninja3/page.html'
# Named form controls override these HTMLFormElement members ([LegacyOverrideBuiltIns]).
FORM_METHODS = {'reset', 'submit', 'requestSubmit', 'checkValidity', 'reportValidity'}


def test_no_form_control_shadows_a_form_method():
    class Controls(HTMLParser):
        depth, shadowing = 0, []

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == 'form':
                self.depth += 1
            elif self.depth and FORM_METHODS & {attrs.get('id'), attrs.get('name')}:
                self.shadowing.append((tag, attrs.get('id'), attrs.get('name')))

        def handle_endtag(self, tag):
            if tag == 'form':
                self.depth -= 1

    parser = Controls()
    parser.feed(PAGE.read_text(encoding='utf-8'))
    assert parser.shadowing == []


def bots_route(bots):
    from aiohttp import web

    async def handler(request):
        return web.json_response({'success': True, 'data': {'bots': bots}})

    return handler


def chrome():
    path = os.environ.get('NINJA3_CHROME') or shutil.which('google-chrome') or shutil.which('chromium')
    if not path:
        pytest.skip('未找到 Chrome／Chromium，浏览器页面回归未运行')
    pytest.importorskip('playwright.async_api', reason='未安装 playwright，浏览器页面回归未运行')
    return path


@pytest.mark.parametrize('verified', [True, False], ids=['verified', 'exhausted'])
async def test_owner_can_verify_from_the_real_emergency_page_after_key_recovery(changing, monkeypatch, verified):
    executable = chrome()
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from playwright.async_api import async_playwright, expect

    from core.base.config import cfg
    from web import auth
    from web.api import get_routes

    host = changing
    host.center.change_result = httpx.ReadTimeout('synthetic-response-detail')
    original_key = host.key_file.read_bytes()
    monkeypatch.setenv('NINJA3_INTENT_KEY_FILE', str(host.key_file))
    change = host.tasks.protocol
    verification_center = FakeCenter()
    matching_identity = verification_center.identity
    verification_center.identity = {}
    verifier = partial(verify_password, transport=httpx.MockTransport(verification_center.handle))

    async def reload_key(key):
        host.key_file.write_bytes(key)
        await host.plugins.reload('ninja3')
        host.tasks = host.ninja().password_tasks
        host.tasks.protocol = change
        host.tasks.verifier = verifier

    host.tasks.verifier = verifier
    await confirm_global(host, '忍3紧急模式')
    await wait_emergency(host)
    receipt = (await private_messages(host))[-1]
    assert (await host.ninja_api('GET', 'emergency', authenticated=False))[0] == 401
    bots = [{**bot, 'secret': 'fake-web-test-secret'} for bot in cfg.get_bot_configs()]
    monkeypatch.setattr(cfg, 'get_bot_configs', lambda: bots)
    app = web.Application()
    app.add_routes(get_routes())
    async with TestServer(app, host='127.0.0.1') as server, async_playwright() as playwright:
        base = str(server.make_url('/'))
        url = str(server.make_url('/api/web-pages/ninja3'))
        browser = await playwright.chromium.launch(executable_path=executable, headless=True)
        try:
            context = await browser.new_context()
            page = await context.new_page()
            assert (await page.goto(url)).status == 401
            await context.add_cookies([{'name': auth.SESSION_COOKIE, 'value': 'group-test', 'url': base}])
            assert (await page.goto(url)).status == 200
            heading = page.get_by_role('heading', name='紧急改密记录')
            await expect(heading).to_be_visible()
            assert (await heading.inner_text()) in receipt
            await page.select_option('#bot', 'bot-a')
            await expect(page.locator('#emergency-details')).to_be_visible()
            await page.locator('#emergency-details > summary').click()
            row = page.locator('#emergency-rows li', has_text='账号A')
            command = row.locator('code', has_text='忍3核验')
            await expect(command).to_contain_text('忍3核验 ')
            qq_command = await command.inner_text()
            assert qq_command.split()[1] not in receipt

            await page.select_option('#bot', 'bot-b')
            await expect(command).to_have_count(0)
            await expect(page.locator('#emergency-status')).to_have_text('暂无紧急改密记录')
            await page.select_option('#bot', 'bot-a')
            await expect(command).to_have_text(qq_command)
            await expect(command).not_to_be_visible()
            await page.locator('#emergency-details > summary').click()
            await expect(command).to_be_visible()
            task = {'id': qq_command.split()[1]}
            before = await task_info(host, task)
            assert before['verification_attempts'] == 1
            assert len(verification_center.requests) == 3
            change_requests = len(host.center.requests)

            await reload_key(Fernet.generate_key())
            await page.get_by_role('button', name='重新加载').click()
            await expect(row).to_contain_text('待既有密钥恢复后核验')
            await expect(command).to_have_count(0)
            await host.event('忍3紧急状态', user='owner-a')
            receipt = (await private_messages(host))[-1]
            assert '待原有改密设置恢复后核验 1 个账号' in receipt and '查看详情' in receipt and '当前可核验' not in receipt
            assert task['id'] not in receipt

            await host.event(qq_command, user='owner-a')
            await host.finished()
            hint = '待用密码无法恢复，请恢复同一密钥及读取权限并重载忍3插件，账号保持暂停'
            assert (await private_messages(host))[-1] == hint
            status, response = await host.action(task, 'verify')
            assert status == 422 and response['error'] == hint
            await host.finished()
            after = await task_info(host, task)
            assert after == before
            assert host.tasks.is_paused('bot-a', host.account['id'])
            assert len(verification_center.requests) == 3
            assert len(host.center.requests) == change_requests

            await reload_key(original_key)
            await page.get_by_role('button', name='重新加载').click()
            await expect(command).to_have_text(qq_command)
            if verified:
                verification_center.identity = matching_identity
            verification_center.block_path = '/env.js'
            await host.event(qq_command, user='owner-a')
            try:
                await asyncio.wait_for(verification_center.entered.wait(), timeout=5)
                status, response = await host.action(task, 'verify')
                assert status == 422 and response['error'] == '任务正在处理中，请稍后再核验'
            finally:
                verification_center.release.set()
            await host.finished()
            await page.get_by_role('button', name='重新加载').click()
            await expect(row).to_contain_text('已核验成功' if verified else '核验次数已用完，请人工核对')
            await expect(command).to_have_count(0)
            after = await task_info(host, task)
            assert after['verification_attempts'] == 2
            assert host.tasks.is_paused('bot-a', host.account['id']) is not verified
            if not verified:
                await host.event(qq_command, user='owner-a')
                assert '核验次数已达上限' in (await private_messages(host))[-1]
                assert (await task_info(host, task))['verification_attempts'] == 2
            assert len(verification_center.requests) == 6
            assert len(host.center.requests) == change_requests
            assert host.center.changes == 1
        finally:
            await browser.close()


@pytest.mark.parametrize('legacy_timezone', ['', None, 'Asia/\nTokyo'], ids=['empty', 'null', 'embedded-newline'])
async def test_rotation_defaults_and_legacy_timezone_in_authenticated_browser(menu, monkeypatch, legacy_timezone):
    executable = chrome()
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from playwright.async_api import async_playwright, expect

    from core.base.config import cfg
    from web import auth
    from web.api import get_routes

    host = menu
    default = await host.setup()
    legacy = await host.setup(name='账号B')
    other = await host.setup(bot='bot-b', group='group-b', name='另一个 Bot 的账号', enabled=False)
    race = await host.setup(name='账号C')
    displayed_legacy = json.dumps(legacy_timezone) if legacy_timezone else ''
    repaired_zone = 'Asia/Tokyo' if legacy_timezone else 'UTC'
    default_id, legacy_id, other_id = (account['id'] for account in (default, legacy, other))
    store = host.ninja().store
    legacy_settings = {'cron_enabled': True, 'cron': '0 4 * * *', 'timezone': legacy_timezone}
    await store.put('bot-a', ROTATION_COLLECTION, legacy_id, {'settings': legacy_settings})
    legacy_cron = '0 4 * * 5\n,6'
    broken = await host.setup(name='损坏计划')
    broken_path = f'accounts/{broken["id"]}/rotation'
    await store.put('bot-a', ROTATION_COLLECTION, broken['id'], {
        'settings': {'cron_enabled': True, 'cron': legacy_cron},
    })
    other_path = f'accounts/{other_id}/rotation'
    assert (await host.ninja_api('PATCH', other_path, {'timezone': 'Asia/Tokyo'}, bot='bot-b'))[0] == 200
    other_before = await store.get('bot-b', ROTATION_COLLECTION, other_id)

    bots = [{**bot, 'secret': 'fake-web-test-secret'} for bot in cfg.get_bot_configs()]
    monkeypatch.setattr(cfg, 'get_bot_configs', lambda: bots)
    app = web.Application()
    app.add_routes(get_routes())
    async with TestServer(app, host='127.0.0.1') as server, async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=executable, headless=True)
        try:
            base = str(server.make_url('/'))
            context = await browser.new_context()
            page = await context.new_page()
            url = str(server.make_url('/api/web-pages/ninja3'))
            assert (await page.goto(url)).status == 401
            await context.add_cookies([{'name': auth.SESSION_COOKIE, 'value': 'group-test', 'url': base}])
            assert (await page.goto(url)).status == 200
            cron, zone = page.locator('#rotation-cron'), page.locator('#rotation-timezone')
            enabled = page.locator('#rotation-cron-enabled')
            delay = page.locator('#rotation-delay')
            reload = page.get_by_role('button', name='重新加载')

            async def pick(account, page=page):
                if not await page.locator('#rotation-account').is_visible():
                    await page.locator('#rotation-section > summary').click()
                await page.select_option('#rotation-account', account['id'])
                await expect(page.locator('#rotation-title')).to_have_text(account['name'] + ' · 自动改密')
                await expect(page.locator('#rotation-form')).to_be_visible()

            async def save(fields, status=200):
                async with page.expect_response(lambda r: r.request.method == 'PATCH' and '/rotation?' in r.url) as result:
                    await page.click('#rotation-save')
                response = await result.value
                assert response.status == status
                assert response.request.post_data_json == fields
                await expect(page.locator('#rotation-save')).to_be_enabled()

            await page.select_option('#bot', 'bot-a')
            await pick(broken)
            await expect(cron).to_have_value(json.dumps(legacy_cron))
            await expect(page.locator('#rotation-schedule-error')).to_be_visible()
            await delay.fill('28')
            await save({'delay_minutes': 28})
            assert (await host.ninja_api('GET', broken_path))[1]['data']['cron'] == legacy_cron
            await cron.fill('0 4 * * 5,6')
            await save({'cron': '0 4 * * 5,6'})
            await expect(page.locator('#rotation-schedule-error')).to_be_hidden()
            repaired = (await host.ninja_api('GET', broken_path))[1]['data']
            assert repaired['cron'] == '0 4 * * 5,6'
            assert repaired['delay_minutes'] == 28

            await pick(race)
            await expect(cron).to_have_value('0 3 * * 5')
            other_tab = await context.new_page()
            assert (await other_tab.goto(url)).status == 200
            await other_tab.select_option('#bot', 'bot-a')
            await pick(race, other_tab)
            await other_tab.fill('#rotation-cron', '0 4 * * *')
            async with other_tab.expect_response(lambda r: r.request.method == 'PATCH' and '/rotation?' in r.url) as result:
                await other_tab.click('#rotation-save')
            assert (await result.value).ok
            await other_tab.close()
            await enabled.check()
            await save({'cron_enabled': True, 'cron': '0 3 * * 5'}, 409)
            await expect(page.locator('#status')).to_contain_text('重新加载')
            assert (await store.get('bot-a', ROTATION_COLLECTION, race['id']))['settings'] == {'cron': '0 4 * * *'}

            await pick(default)
            await expect(cron).to_have_value('0 3 * * 5')
            await expect(zone).to_have_value('Asia/Shanghai')
            await expect(enabled).not_to_be_checked()
            assert await store.get('bot-a', ROTATION_COLLECTION, default_id) is None
            await enabled.check()
            await save({'cron_enabled': True, 'cron': '0 3 * * 5'})
            await cron.fill('')
            await save({'cron': ''}, 422)
            await enabled.uncheck()
            await save({'cron_enabled': False, 'cron': ''})
            await expect(cron).to_have_value('0 3 * * 5')
            assert (await store.get('bot-a', ROTATION_COLLECTION, default_id))['settings']['cron'] == ''

            await rotation_accounts(host, group='group-a')
            await press(host, '选择 1')
            assert '定时改密：开启（每周五 03:00，北京时间）' in str(await press(host, '开启定时改密'))
            await reload.click()
            await expect(enabled).to_be_checked()
            await expect(cron).to_have_value('0 3 * * 5')
            assert (await store.get('bot-a', ROTATION_COLLECTION, default_id))['settings']['cron'] == '0 3 * * 5'

            await pick(legacy)
            await expect(zone).to_have_value(displayed_legacy)
            await expect(page.locator('#rotation-schedule-error')).to_be_visible()
            await delay.fill('27')
            await save({'delay_minutes': 27})
            await enabled.uncheck()
            await save({'cron_enabled': False})
            await enabled.check()
            await save({'cron_enabled': True}, 422)
            assert (await store.get('bot-a', ROTATION_COLLECTION, legacy_id))['settings'] == {
                **legacy_settings, 'cron_enabled': False, 'delay_minutes': 27,
            }

            await page.select_option('#bot', 'bot-b')
            await expect(page.locator('#rotation-account option', has_text='账号B')).to_have_count(0)
            await pick(other)
            await expect(cron).to_have_value('0 3 * * 5')
            await expect(zone).to_have_value('Asia/Tokyo')
            await expect(enabled).not_to_be_checked()
            accounts = (await host.ninja_api(bot='bot-b'))[1]['data']
            assert [(account['id'], account['enabled']) for account in accounts] == [(other_id, False)]
            assert await store.get('bot-b', ROTATION_COLLECTION, other_id) == other_before
            await page.select_option('#bot', 'bot-a')
            await pick(legacy)
            await expect(zone).to_have_value(displayed_legacy)
            await expect(delay).to_have_value('27')
            await expect(enabled).not_to_be_checked()
            await zone.fill(repaired_zone)
            await save({'timezone': repaired_zone})
            await expect(page.locator('#rotation-schedule-error')).to_be_hidden()
            await enabled.check()
            await save({'cron_enabled': True})
            assert (await store.get('bot-a', ROTATION_COLLECTION, legacy_id))['settings'] == {
                **legacy_settings, 'timezone': repaired_zone, 'delay_minutes': 27,
            }
        finally:
            await browser.close()


@pytest.mark.parametrize('first_response', ['lost', 'lost_prefill', 'gateway_error', 'incomplete', 'validation_error'])
async def test_rotation_save_can_retry_after_a_failed_response(menu, first_response):
    executable = chrome()
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from playwright.async_api import async_playwright

    from web import auth
    from web.api import handle_ext_route

    host = menu
    account = await host.setup()
    path = f'accounts/{account["id"]}/rotation'
    assert (await host.ninja_api('PATCH', path, {'delay_minutes': 17}))[0] == 200
    await rotation_accounts(host, group='group-a')
    await press(host, '选择 1')
    validation_error = first_response == 'validation_error'
    lost_prefill = first_response == 'lost_prefill'
    handled, release_response = asyncio.Event(), asyncio.Event()
    patches = []

    async def index(request):
        return web.Response(text=PAGE.read_text(encoding='utf-8'), content_type='text/html')

    async def extension(request):
        response = await handle_ext_route(request)
        if request.method == 'PATCH' and request.path.endswith('/rotation'):
            patches.append(await request.json())
            if len(patches) == 1:
                assert response.status == (422 if validation_error else 200)
                handled.set()
                await asyncio.wait_for(release_response.wait(), 10)
                if first_response == 'gateway_error':
                    return web.json_response({'success': False, 'error': '网关超时'}, status=504)
                if first_response == 'incomplete':
                    return web.json_response({'success': True})
        return response

    app = web.Application()
    app.router.add_get('/', index)
    app.router.add_get('/api/bots', bots_route([{'appid': 'bot-a', 'name': 'Bot A'}]))
    app.router.add_route('*', '/api/ext/{tail:.*}', extension)
    async with TestServer(app, host='127.0.0.1') as server, async_playwright() as playwright:
        base = str(server.make_url('/'))
        browser = await playwright.chromium.launch(executable_path=executable, headless=True)
        try:
            context = await browser.new_context()

            async def network(route):
                if not route.request.url.startswith(base):
                    await route.abort()
                elif first_response in ('lost', 'lost_prefill') and route.request.method == 'PATCH' and not patches:
                    assert (await route.fetch()).ok
                    await route.abort('failed')
                else:
                    await route.continue_()

            await context.route('**/*', network)
            await context.add_cookies([{'name': auth.SESSION_COOKIE, 'value': 'group-test', 'url': base}])
            page = await context.new_page()
            page.set_default_timeout(5000)
            await page.goto(base)
            await page.click('#rows tr:has-text("账号A") summary:text-is("账号设置")')
            await page.click('#rows tr:has-text("账号A") button:text-is("自动改密")')
            await page.wait_for_selector('#rotation-form', state='visible')
            await page.fill('#rotation-delay', '29')
            if lost_prefill:
                await page.check('#rotation-cron-enabled')
            if validation_error:
                await page.fill('#rotation-timezone', 'Invalid/Timezone')
            await page.click('#rotation-save')
            await asyncio.wait_for(handled.wait(), 5)
            assert (await host.ninja_api('GET', path))[1]['data']['delay_minutes'] == (17 if validation_error else 29)
            assert await page.is_disabled('#rotation-save')
            await page.fill('#rotation-delay', '17')
            if validation_error:
                await page.fill('#rotation-timezone', 'UTC')
            assert '设置已保存' in str(await press(host, '开启查密后延时改密'))
            release_response.set()
            await page.wait_for_selector('#rotation-save:enabled')
            assert await page.input_value('#rotation-delay') == '17'
            messages = {
                'lost': 'Failed to fetch',
                'lost_prefill': '本次设置已保存，表单还有未保存的修改',
                'gateway_error': '网关超时',
                'incomplete': '未收到完整的改密设置',
                'validation_error': '时区须为有效的 IANA 名称',
            }
            assert messages[first_response] in await page.text_content('#status')

            await page.click('#rotation-save')
            await page.wait_for_selector('#rotation-save:enabled')
            assert await page.text_content('#status') == '自动改密设置已保存'
            if validation_error:
                assert patches == [{'delay_minutes': 29, 'timezone': 'Invalid/Timezone'}, {'timezone': 'UTC'}]
            elif lost_prefill:
                assert patches == [
                    {'cron_enabled': True, 'cron': '0 3 * * 5', 'delay_minutes': 29},
                    {'delay_minutes': 17},
                ]
                assert await page.is_checked('#rotation-cron-enabled')
            else:
                assert patches == [{'delay_minutes': 29}, {'delay_minutes': 17}]
            settings = (await host.ninja_api('GET', path))[1]['data']
            assert settings['delay_minutes'] == 17
            assert settings['after_query_enabled'] is True
            assert settings['timezone'] == ('UTC' if validation_error else 'Asia/Shanghai')
            await page.click('#rotation-save')
            assert await page.text_content('#status') == '设置没有改动'
        finally:
            release_response.set()
            await browser.close()


async def test_account_form_new_edit_delete_and_rejection_in_a_real_browser(ninja):
    executable = chrome()
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from playwright.async_api import async_playwright

    from web import auth
    from web.api import handle_ext_route

    host = ninja
    await host.ninja_api('POST', 'groups', {'group': 'group-a', 'enabled': True})
    app = web.Application()

    async def index(request):
        return web.Response(text=PAGE.read_text(encoding='utf-8'), content_type='text/html')

    first_saved, release_response = asyncio.Event(), asyncio.Event()
    delays = []

    async def extension(request):
        response = await handle_ext_route(request)
        if request.method == 'PATCH' and request.path.endswith('/rotation'):
            delay = (await request.json()).get('delay_minutes')
            delays.append(delay)
            if delay == 29:
                first_saved.set()
                await asyncio.wait_for(release_response.wait(), 10)
        return response

    app.router.add_get('/', index)
    app.router.add_get('/api/bots', bots_route([{'appid': 'bot-a', 'name': 'Bot A'}]))
    app.router.add_route('*', '/api/ext/{tail:.*}', extension)
    server = TestServer(app, host='127.0.0.1')
    await server.start_server()
    base = str(server.make_url('/'))
    errors = []

    async def accounts():
        return {a['name']: a for a in (await host.ninja_api())[1]['data']}

    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(executable_path=executable, headless=True)
            context = await browser.new_context()
            await context.add_cookies([{'name': auth.SESSION_COOKIE, 'value': 'group-test', 'url': base}])
            page = await context.new_page()
            page.set_default_timeout(5000)
            page.on('pageerror', lambda error: errors.append(str(error)))
            await page.goto(base)
            # A single configured Bot is selected and loaded without any input.
            await page.wait_for_function("() => document.getElementById('status').textContent.startsWith('已加载')")

            async def save(expect):
                # Discard the previous result so a repeated success cannot satisfy this wait.
                await page.locator('#status').evaluate("element => element.textContent = ''")
                async with page.expect_response(
                    lambda response: '/api/ext/ninja3/accounts' in response.url and response.request.method in {'POST', 'PATCH'}
                ) as submitted:
                    await page.click('#account button:not([type])')
                response = await submitted.value
                try:
                    await page.wait_for_function('text => document.getElementById("status").textContent.includes(text)', arg=expect)
                except Exception:
                    raise AssertionError(f'页面未显示“{expect}”：状态={await page.text_content("#status")!r} 页面错误={errors}') from None
                message = await page.text_content('#status')
                result = await response.json()
                if response.ok:
                    sync = {'not_needed': '启用状态未变，未改授权', 'saved': '已同步本账号', 'unavailable': '授权模块不可用', 'failed': '失败'}
                    assert message == '账号已保存；授权同步：' + sync[result['data']['acl_sync']['status']]
                else:
                    assert message == result['error']
                return message

            async def fill(name, login, password):
                await page.fill('#name', name)
                await page.fill('#login', login)
                await page.fill('#password', password)

            await page.locator('#account-editor > summary').click()
            # 1. Create A: the list refreshes and the status shows this save's actual sync result.
            await fill('账号A', 'fake-login-a', 'fake-pass-a')
            await page.check('#enabled')
            assert await save('账号已保存') == '账号已保存；授权同步：已同步本账号'
            assert '账号A' in await page.text_content('#rows')
            a = (await accounts())['账号A']
            # 2. Edit A, press 新增, fill B and save: a second ID; A's credentials untouched.
            await page.locator('#rows tr:has-text("账号A") details:not([open]) > summary:text-is("账号设置")').click()
            await page.click('#rows tr:has-text("账号A") button:text("编辑")')
            await page.click('#account button:text("新增")')
            assert await page.input_value('#name') == ''
            assert await page.input_value('#id') == ''
            await fill('账号B', 'fake-login-b', 'fake-pass-b')
            await save('账号已保存')
            saved = await accounts()
            assert set(saved) == {'账号A', '账号B'} and saved['账号B']['id'] != a['id']
            assert (saved['账号A']['id'], saved['账号A']['login']) == (a['id'], 'fake-login-a')
            stored = await host.ninja().store.get('bot-a', 'accounts', a['id'])
            assert stored['password'] == 'fake-pass-a'
            await page.click('#rows tr:has-text("账号A") summary:text-is("账号设置")')
            await page.click('#rows tr:has-text("账号A") button:text-is("自动改密")')
            await page.wait_for_selector('#rotation-form', state='visible')
            assert await page.input_value('#rotation-cron') == '0 3 * * 5'
            assert await page.input_value('#rotation-timezone') == 'Asia/Shanghai'
            assert '每周五 03:00' in await page.text_content('#rotation-cron-help')
            assert not await page.is_checked('#rotation-cron-enabled') and not await page.is_checked('#rotation-query-enabled')
            await page.check('#rotation-cron-enabled')
            await page.fill('#rotation-cron', '0 4 * * *')
            await page.fill('#rotation-timezone', 'Asia/Shanghai')
            await page.check('#rotation-query-enabled')
            await page.fill('#rotation-delay', '17')
            await page.click('#rotation-form button:not([type])')
            await page.wait_for_function("() => document.getElementById('status').textContent === '自动改密设置已保存'")
            status, response = await host.ninja_api('GET', f'accounts/{a["id"]}/rotation')
            assert status == 200 and response['data'] == {
                'cron_enabled': True, 'cron': '0 4 * * *', 'timezone': 'Asia/Shanghai',
                'after_query_enabled': True, 'delay_minutes': 17, 'pending_at': None,
            }
            # A switch changed elsewhere while the form was open survives editing only the delay.
            rotation_path = f'accounts/{a["id"]}/rotation'
            assert (await host.ninja_api('PATCH', rotation_path, {'after_query_enabled': False}))[0] == 200
            await page.fill('#rotation-delay', '29')
            await page.get_by_role('button', name='重新加载').click()
            await page.wait_for_function("() => !document.getElementById('rotation-query-enabled').checked")
            assert await page.input_value('#rotation-delay') == '29'
            save_rotation = page.locator('#rotation-form button:not([type])')
            async with page.expect_response(lambda response: '/rotation' in response.url and response.request.method == 'PATCH') as submitted:
                await save_rotation.click()
                try:
                    await asyncio.wait_for(first_saved.wait(), 5)
                    assert (await host.ninja_api('GET', rotation_path))[1]['data']['delay_minutes'] == 29
                    assert await save_rotation.is_disabled()
                    assert await page.locator('#rotation-account').is_disabled()
                    assert await page.input_value('#rotation-account') == a['id']
                    assert await save_rotation.text_content() == '保存中…'
                    await page.fill('#rotation-delay', '17')
                    await page.locator('#rotation-form').evaluate('form => form.requestSubmit()')
                finally:
                    release_response.set()
            saved_rotation = await submitted.value
            assert saved_rotation.ok and saved_rotation.request.post_data_json == {'delay_minutes': 29}
            assert (await saved_rotation.json())['data']['after_query_enabled'] is False
            await page.wait_for_function("() => !document.getElementById('rotation-query-enabled').checked")
            assert await page.input_value('#rotation-delay') == '17'
            assert await page.text_content('#status') == '本次设置已保存，表单还有未保存的修改'
            assert delays == [17, 29]
            async with page.expect_response(lambda response: '/rotation' in response.url and response.request.method == 'PATCH') as submitted:
                await save_rotation.click()
            restored = await submitted.value
            assert restored.ok and restored.request.post_data_json == {'delay_minutes': 17}
            await page.wait_for_function("() => document.getElementById('status').textContent === '自动改密设置已保存'")
            assert (await host.ninja_api('GET', rotation_path))[1]['data']['delay_minutes'] == 17
            await page.select_option('#rotation-account', saved['账号B']['id'])
            await page.wait_for_selector('#rotation-title:has-text("账号B")', state='visible')
            assert await page.input_value('#rotation-cron') == '0 3 * * 5'
            assert not await page.is_checked('#rotation-cron-enabled') and not await page.is_checked('#rotation-query-enabled')
            await page.select_option('#rotation-account', a['id'])
            await page.wait_for_selector('#rotation-title:has-text("账号A")', state='visible')
            assert await page.input_value('#rotation-cron') == '0 4 * * *'
            await page.fill('#rotation-cron', '')
            async with page.expect_response(lambda response: '/rotation' in response.url and response.request.method == 'PATCH') as submitted:
                await save_rotation.click()
            assert (await submitted.value).status == 422
            await page.wait_for_selector('#rotation-save:enabled')
            assert (await host.ninja_api('GET', rotation_path))[1]['data']['cron'] == '0 4 * * *'
            await page.select_option('#rotation-account', saved['账号B']['id'])
            await page.wait_for_selector('#rotation-title:has-text("账号B")', state='visible')
            assert await page.input_value('#rotation-cron') == '0 3 * * 5'
            assert (await host.ninja_api('PATCH', rotation_path, {'cron_enabled': False}))[0] == 200
            await page.select_option('#rotation-account', a['id'])
            await page.wait_for_selector('#rotation-title:has-text("账号A")', state='visible')
            await page.fill('#rotation-cron', '')
            async with page.expect_response(lambda response: '/rotation' in response.url and response.request.method == 'PATCH') as submitted:
                await save_rotation.click()
            cleared = await submitted.value
            assert cleared.ok and cleared.request.post_data_json == {'cron': ''}
            await page.wait_for_function("() => document.getElementById('rotation-cron').value === '0 3 * * 5'")
            await page.click('#rotation-close')
            # 3. Editing changes only that record; the next 新增 leaves no old ID behind.
            await page.locator('#rows tr:has-text("账号B") details:not([open]) > summary:text-is("账号设置")').click()
            await page.click('#rows tr:has-text("账号B") button:text("编辑")')
            await page.fill('#login', 'fake-login-b2')
            await save('账号已保存')
            saved = await accounts()
            assert (saved['账号A']['login'], saved['账号B']['login']) == ('fake-login-a', 'fake-login-b2') and len(saved) == 2
            await page.click('#account button:text("新增")')
            assert await page.input_value('#id') == ''
            await fill('账号C', 'fake-login-c', 'fake-pass-c')
            await save('账号已保存')
            assert len(await accounts()) == 3
            # 4. Delete: list and form agree, no page error; 新增 still works afterwards.
            await page.locator('#rows tr:has-text("账号C") details:not([open]) > summary:text-is("账号设置")').click()
            await page.click('#rows tr:has-text("账号C") button:text("编辑")')
            page.once('dialog', lambda dialog: dialog.accept())
            await page.click('#rows tr:has-text("账号C") button:text("删除")')
            await page.wait_for_function("() => !document.getElementById('rows').textContent.includes('账号C')")
            assert set(await accounts()) == {'账号A', '账号B'} and await page.input_value('#name') == ''
            assert await page.input_value('#id') == ''
            await fill('账号D', 'fake-login-d', 'fake-pass-d')
            await save('账号已保存')
            assert set(await accounts()) == {'账号A', '账号B', '账号D'}
            # 5. A rejected save reports the error and leaves both server data and the form as they were.
            await page.locator('#rows tr:has-text("账号D") details:not([open]) > summary:text-is("账号设置")').click()
            await page.click('#rows tr:has-text("账号D") button:text("编辑")')
            await page.fill('#name', '账号A')
            assert await save('名称不能重复') == '同一 Bot 下账号名称不能重复'
            assert await page.input_value('#name') == '账号A' and await page.input_value('#login') == 'fake-login-d'
            saved = await accounts()
            assert (saved['账号A']['id'], saved['账号D']['login']) == (a['id'], 'fake-login-d') and len(saved) == 3
            await browser.close()
    finally:
        await server.close()
    assert errors == []


async def test_group_auto_grant_switch_in_a_real_browser(ninja):
    executable = chrome()
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from playwright.async_api import async_playwright

    from web import auth
    from web.api import handle_ext_route

    host = ninja
    app = web.Application()

    async def index(request):
        return web.Response(text=PAGE.read_text(encoding='utf-8'), content_type='text/html')

    app.router.add_get('/', index)
    app.router.add_get('/api/bots', bots_route([{'appid': 'bot-a', 'name': 'Bot A'}]))
    app.router.add_route('*', '/api/ext/{tail:.*}', handle_ext_route)
    server = TestServer(app, host='127.0.0.1')
    await server.start_server()
    base = str(server.make_url('/'))
    errors = []

    async def rules():
        return [r['group'] for r in (await host.access.access_snapshot('bot-a', 'ninja3')).get('join_rules', [])]

    async def stored():
        return {g['group']: g for g in (await host.ninja_api('GET', 'groups'))[1]['data']}

    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(executable_path=executable, headless=True)
            context = await browser.new_context()
            await context.add_cookies([{'name': auth.SESSION_COOKIE, 'value': 'group-test', 'url': base}])
            page = await context.new_page()
            page.set_default_timeout(5000)
            page.on('pageerror', lambda error: errors.append(str(error)))
            await page.goto(base)
            # A single configured Bot is selected and loaded without any input.
            await page.wait_for_function("() => document.getElementById('status').textContent.startsWith('已加载')")
            assert await page.input_value('#bot') == 'bot-a'
            assert not await page.is_checked('#group-auto')
            # A closed group with the switch on stores the intent but syncs no rule.
            await page.locator('#group-settings > summary').click()
            await page.fill('#group', 'group-a')
            await page.check('#group-auto')
            await page.click('#group-form button')
            await page.wait_for_function("() => document.getElementById('status').textContent === '群已保存；授权同步：saved'")
            assert '未开放，入群自动授权（群未开放，不生效）' in await page.text_content('#groups')
            assert (await stored())['group-a']['auto_grant'] is True and await rules() == []
            assert not await page.is_checked('#group-auto')  # the form resets after a save
            # Opening the group from the table keeps the switch and syncs the rule.
            await page.click('#groups tr:has-text("group-a") button:text-is("开放")')
            await page.wait_for_function("() => document.getElementById('groups').textContent.includes('开放，入群自动授权关闭')")
            assert await rules() == ['group-a']
            # The sync log renders after the table within the same refresh.
            await page.wait_for_function("() => document.getElementById('operations').textContent.includes('入群自动授权 false → true')")
            # Turning only the switch off removes the rule and leaves the group open.
            await page.click('#groups tr:has-text("group-a") button:text-is("关闭自动授权")')
            await page.wait_for_function("() => document.getElementById('groups').textContent.includes('开放关闭开启自动授权')")
            assert await rules() == [] and (await stored())['group-a']['enabled'] is True
            # The sync log renders after the table within the same refresh.
            await page.wait_for_function("() => document.getElementById('operations').textContent.includes('入群自动授权 true → false')")
            await page.wait_for_function("() => document.getElementById('acl-status').textContent === '一致'")
            await browser.close()
    finally:
        await server.close()
    assert errors == []


async def test_bot_select_waits_for_a_choice_and_clears_on_switch(ninja):
    executable = chrome()
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from playwright.async_api import async_playwright

    from web import auth
    from web.api import handle_ext_route

    host = ninja
    await host.ninja_api('POST', 'groups', {'group': 'group-a', 'enabled': True})
    app = web.Application()

    async def index(request):
        return web.Response(text=PAGE.read_text(encoding='utf-8'), content_type='text/html')

    app.router.add_get('/', index)
    app.router.add_get('/api/bots', bots_route([{'appid': 'bot-a', 'name': 'Bot A'}, {'appid': 'bot-b', 'name': 'Bot B'}]))
    app.router.add_route('*', '/api/ext/{tail:.*}', handle_ext_route)
    server = TestServer(app, host='127.0.0.1')
    await server.start_server()
    base = str(server.make_url('/'))
    errors = []
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(executable_path=executable, headless=True)
            context = await browser.new_context()
            await context.add_cookies([{'name': auth.SESSION_COOKIE, 'value': 'group-test', 'url': base}])
            page = await context.new_page()
            page.set_default_timeout(5000)
            page.on('pageerror', lambda error: errors.append(str(error)))
            await page.goto(base)
            # Several Bots: nothing is guessed or loaded until the owner picks one.
            await page.wait_for_function("() => document.getElementById('status').textContent === '请先选择机器人'")
            assert await page.input_value('#bot') == ''
            assert await page.text_content('#groups') == ''
            await page.click('#refresh')
            await page.wait_for_function("() => document.getElementById('status').textContent === '请先选择机器人'")
            await page.select_option('#bot', 'bot-a')
            await page.wait_for_function("() => document.getElementById('status').textContent === '已加载 1 个群、0 个账号'")
            assert 'group-a' in await page.text_content('#groups')
            # Switching Bot drops the previous Bot's rows and form state before loading the new one.
            await page.locator('#account-editor > summary').click()
            await page.fill('#name', '未保存的账号')
            await page.select_option('#bot', 'bot-b')
            await page.wait_for_function("() => document.getElementById('status').textContent === '已加载 0 个群、0 个账号'")
            assert await page.text_content('#groups') == '' and await page.input_value('#name') == ''
            await page.select_option('#bot', '')
            await page.wait_for_function("() => document.getElementById('status').textContent === '请先选择机器人'")
            await browser.close()
    finally:
        await server.close()
    assert errors == []



@pytest.mark.parametrize('case', ['normal', 'lost_reply', 'key_unavailable', 'unsubmitted', 'retry', 'emergency_retry', 'unknown'])
async def test_single_password_change_from_the_page(changing, monkeypatch, case):
    executable = chrome()
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from playwright.async_api import async_playwright, expect

    from core.base.config import cfg
    from web import auth
    from web.api import get_routes

    host = changing
    original_protocol = host.tasks.protocol
    if case in {'retry', 'emergency_retry'}:
        host.center.change_result = httpx.Response(200, json={'code': 1300})
    if case == 'unknown':
        host.center.change_result = httpx.ReadTimeout('synthetic-response-detail')
    if case == 'key_unavailable':
        original = host.key_file.read_bytes()
        monkeypatch.setenv('NINJA3_INTENT_KEY_FILE', str(host.key_file))
        host.key_file.unlink()
        await host.plugins.reload('ninja3')
    bots = [{**bot, 'secret': 'fake-web-test-secret'} for bot in cfg.get_bot_configs()]
    monkeypatch.setattr(cfg, 'get_bot_configs', lambda: bots)
    app = web.Application()
    app.add_routes(get_routes())
    async with TestServer(app, host='127.0.0.1') as server, async_playwright() as playwright:
        base = str(server.make_url('/'))
        browser = await playwright.chromium.launch(executable_path=executable, headless=True)
        try:
            context = await browser.new_context(viewport={'width': 390, 'height': 840}, is_mobile=True, has_touch=True)
            await context.add_cookies([{'name': auth.SESSION_COOKIE, 'value': 'group-test', 'url': base}])
            page = await context.new_page()
            page.set_default_timeout(5000)
            if case == 'lost_reply':
                async def drop_confirmation(route):
                    assert (await route.fetch()).ok
                    await route.abort('failed')

                await page.route('**/password-tasks/*/confirm?*', drop_confirmation)
            assert (await page.goto(str(server.make_url('/api/web-pages/ninja3')))).status == 200
            await page.select_option('#bot', 'bot-a')
            button = page.get_by_role('button', name='换密码', exact=True)
            if case == 'key_unavailable':
                await expect(page.locator('#password-readiness')).to_contain_text('改密暂不可用')
                await expect(button).to_be_disabled()
                await expect(page.get_by_role('button', name='同步密码', exact=True)).to_be_enabled()
                assert str(host.key_file) not in await page.locator('#password-readiness').inner_text()
                await page.get_by_text('查看处理方法', exact=True).click()
                await expect(page.get_by_text('请在后台恢复这套数据原有的改密密钥', exact=False)).to_be_visible()
                assert not host.center.requests
                host.key_file.write_bytes(original)
                host.key_file.chmod(0o600)
                await host.plugins.reload('ninja3')
                host.tasks = host.ninja().password_tasks
                host.tasks.protocol = original_protocol
                await page.get_by_role('button', name='重新加载').click()
            await expect(page.get_by_text('改密可用', exact=True)).to_be_visible()
            await button.click()
            await expect(page.get_by_text('为「账号A」换一个随机密码？')).to_be_visible()
            assert host.center.changes == 0
            await page.get_by_role('button', name='取消', exact=True).click()
            assert host.center.changes == 0
            await button.click()
            if case == 'unsubmitted':
                await expect(page.get_by_role('button', name='确认换密码')).to_be_enabled()
                monkeypatch.setattr(host.tasks.cipher, '_fernet', None)
                await page.get_by_role('button', name='确认换密码').click()
                await expect(page.locator('#password-prompt')).to_contain_text('请取消后重新选择')
                await page.get_by_role('button', name='取消', exact=True).click()
                await page.get_by_role('button', name='重新加载').click()
                row = page.locator('#recent-tasks li', has_text='账号A')
                await expect(row).to_contain_text('没有改')
                await expect(row).to_contain_text('尚未提交')
                assert not host.center.requests
                return
            if case == 'lost_reply':
                await page.get_by_role('button', name='确认换密码').click()
                await expect(page.locator('#password-review')).not_to_be_visible()
            else:
                async with page.expect_response(lambda response: response.url.split('?')[0].endswith('/confirm')) as confirmed:
                    await page.get_by_role('button', name='确认换密码').click()
                assert (await confirmed.value).ok
            await host.finished()
            if case == 'emergency_retry':
                assert (await host.ninja_api('POST', 'emergency', {}))[0] == 200
                await wait_emergency(host)
            await page.get_by_role('button', name='重新加载').click()
            results = page.locator('#emergency-preview' if case == 'emergency_retry' else '#recent-tasks')
            detail = page.locator('#emergency-details' if case == 'emergency_retry' else '#recent-tasks details').first
            retry = detail.get_by_role('button', name='重试这次改密')
            if case in {'retry', 'emergency_retry'}:
                await expect(results.get_by_text('没有改', exact=True)).to_be_visible()
                await expect(retry).not_to_be_visible()
                await detail.locator('summary').click()
                host.center.change_result = httpx.Response(200, json={'code': 100})
                page.once('dialog', lambda dialog: dialog.accept())
                async with page.expect_response(lambda response: response.url.split('?')[0].endswith('/retry')) as retried:
                    await retry.click()
                assert (await retried.value).ok
                await host.finished()
                await page.get_by_role('button', name='重新加载').click()
            if case == 'unknown':
                await expect(results.get_by_text('需要确认', exact=True)).to_be_visible()
                await expect(retry).to_have_count(0)
            else:
                await expect(results.get_by_text('已改好', exact=True)).to_be_visible()
            assert host.center.changes == (2 if case in {'retry', 'emergency_retry'} else 1)
            if case == 'emergency_retry':
                await expect(detail.locator('code', has_text='忍3任务')).to_be_visible()
                await host.event('忍3紧急状态', user='owner-a')
                assert '已改好 1' in (await private_messages(host))[-1]
                return
            task_command = detail.locator('code', has_text='忍3任务')
            await expect(task_command).not_to_be_visible()
            await detail.locator('summary').click()
            await expect(task_command).to_be_visible()
            if case == 'unknown':
                await expect(detail.locator('code', has_text='忍3核验')).to_be_visible()
                assert 'synthetic-response-detail' not in await detail.inner_text()
            assert await page.evaluate('document.documentElement.scrollWidth === window.innerWidth')
        finally:
            await browser.close()


async def test_sync_game_password_from_the_account_list(changing, monkeypatch):
    executable = chrome()
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from playwright.async_api import async_playwright, expect

    from core.base.config import cfg
    from web import auth
    from web.api import get_routes

    host = changing
    await host.setup(name='同一 Bot 的另一个账号')
    other_bot_account = await host.setup(bot='bot-b', group='group-b', password='fixture-other-bot')
    account_path = f'accounts/{host.account["id"]}'
    rotation_path = f'{account_path}/rotation'
    assert (await host.ninja_api('PATCH', rotation_path, {'after_query_enabled': True, 'delay_minutes': 1440}))[0] == 200
    assert (await host.say('账号 账号A', user='MEMBERA'))[-1] == OLD
    before_rotation = (await host.ninja_api('GET', rotation_path))[1]['data']
    assert before_rotation['pending_at'] is not None
    before_acl = await host.access.access_snapshot('bot-a', 'ninja3')
    new_password = '  fixture-password-with-spaces  '
    assert (await host.ninja_api('PATCH', account_path, {'password': new_password}, authenticated=False))[0] == 401

    bots = [{**bot, 'secret': 'fake-web-test-secret'} for bot in cfg.get_bot_configs()]
    monkeypatch.setattr(cfg, 'get_bot_configs', lambda: bots)
    app = web.Application()
    app.add_routes(get_routes())
    submitted, release = asyncio.Event(), asyncio.Event()
    patches = []
    async with TestServer(app, host='127.0.0.1') as server, async_playwright() as playwright:
        base = str(server.make_url('/'))
        browser = await playwright.chromium.launch(executable_path=executable, headless=True)
        try:
            context = await browser.new_context(viewport={'width': 390, 'height': 840}, is_mobile=True, has_touch=True)

            async def network(route):
                request = route.request
                if not request.url.startswith(base):
                    await route.abort()
                elif request.method == 'PATCH':
                    patches.append((request.url, request.post_data_json))
                    response = await route.fetch()
                    assert response.ok
                    submitted.set()
                    await asyncio.wait_for(release.wait(), 10)
                    await route.fulfill(response=response)
                else:
                    await route.continue_()

            await context.route('**/*', network)
            page = await context.new_page()
            page.set_default_timeout(5000)
            url = str(server.make_url('/api/web-pages/ninja3'))
            assert (await page.goto(url)).status == 401
            await context.add_cookies([{'name': auth.SESSION_COOKIE, 'value': 'group-test', 'url': base}])
            assert (await page.goto(url)).status == 200
            bot = page.locator('#bot')
            await bot.select_option('bot-a')
            account = page.get_by_role('row').filter(has_text='账号A')
            sync = account.get_by_role('button', name='同步密码', exact=True)
            form = page.locator('#sync-password-form')
            password = form.get_by_label('游戏里已改好的密码')
            await expect(account.get_by_role('button', name='换密码', exact=True)).to_be_visible()
            await sync.click()
            await expect(form).to_contain_text('bot-a')
            await expect(form).to_contain_text('账号A')
            await expect(password).to_have_attribute('type', 'password')
            await expect(password).to_have_value('')
            await password.fill('fixture-cancel')
            await form.get_by_role('button', name='取消').click()
            await expect(form).to_be_hidden()

            await sync.click()
            await expect(password).to_have_value('')
            await password.fill('fixture-wrong-account')
            await page.get_by_role('row').filter(has_text='同一 Bot 的另一个账号').get_by_role('button', name='同步密码').click()
            await expect(form).to_contain_text('同一 Bot 的另一个账号')
            await expect(password).to_have_value('')
            await password.fill('fixture-wrong-bot')
            await bot.select_option('bot-b')
            await expect(form).to_be_hidden()
            await sync.click()
            await expect(form).to_contain_text('bot-b')
            await expect(password).to_have_value('')
            await bot.select_option('bot-a')
            await expect(form).to_be_hidden()
            assert not patches and not host.center.requests

            await sync.click()
            await password.fill(new_password)
            save = form.get_by_role('button', name='保存', exact=True)
            await save.evaluate('(button) => { button.click(); button.click(); }')
            await asyncio.wait_for(submitted.wait(), 5)
            await expect(form.get_by_role('button', name='保存中…')).to_be_disabled()
            await expect(form.get_by_role('button', name='取消')).to_be_disabled()
            await bot.select_option('bot-b')
            await expect(form).to_be_hidden()
            release.set()
            feedback = page.locator('#sync-password-status')
            await expect(feedback).to_contain_text('已更新机器人保存的密码，未验证游戏密码')
            await expect(feedback).to_contain_text('bot-a')
            await expect(feedback).to_contain_text('账号A')
            await expect(feedback).not_to_contain_text('fixture-password')
            await expect(password).to_have_value('')
            assert patches == [(f'{base}api/ext/ninja3/{account_path}?bot=bot-a', {'password': new_password})]
        finally:
            release.set()
            await browser.close()

    assert (await host.ninja_api('GET', rotation_path))[1]['data'] == {**before_rotation, 'pending_at': None}
    assert await host.access.access_snapshot('bot-a', 'ninja3') == before_acl
    assert (await host.say('账号 账号A', user='MEMBERA'))[-1] == new_password
    assert (await host.ninja().store.get('bot-b', 'accounts', other_bot_account['id']))['password'] == 'fixture-other-bot'
    assert not host.center.requests
    assert await host.tasks.list('bot-a') == []


@pytest.mark.parametrize('case', ['conflict', 'rebound', 'rejected', 'lost', 'incomplete', 'timeout'])
async def test_sync_password_shows_rejections_and_uncertain_results(changing, monkeypatch, case):
    executable = chrome()
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from playwright.async_api import async_playwright, expect

    from core.base.config import cfg
    from web import auth
    from web.api import get_routes

    host = changing
    if case == 'conflict':
        host.center.block_path = '/env.js'
        task = await host.select()
        assert (await host.action(task))[0] == 200
        await asyncio.wait_for(host.center.entered.wait(), 5)
    bots = [{**bot, 'secret': 'fake-web-test-secret'} for bot in cfg.get_bot_configs()]
    monkeypatch.setattr(cfg, 'get_bot_configs', lambda: bots)
    app = web.Application()
    app.add_routes(get_routes())
    patch_statuses = []
    password = '   ' if case == 'rejected' else 'fixture-new-password'
    timeout_seen, route_finished = asyncio.Event(), asyncio.Event()
    async with TestServer(app, host='127.0.0.1') as server, async_playwright() as playwright:
        base = str(server.make_url('/'))
        browser = await playwright.chromium.launch(executable_path=executable, headless=True)
        try:
            context = await browser.new_context()
            if case == 'timeout':
                await context.add_init_script('AbortSignal.timeout = AbortSignal.timeout.bind(AbortSignal, 500)')

            async def network(route):
                if not route.request.url.startswith(base):
                    await route.abort()
                elif route.request.method == 'PATCH':
                    response = await route.fetch()
                    patch_statuses.append(response.status)
                    if case == 'lost':
                        await route.abort('failed')
                    elif case == 'incomplete':
                        await route.fulfill(json={'data': {'id': host.account['id']}})
                    elif case == 'timeout':
                        await asyncio.wait_for(timeout_seen.wait(), 8)
                        await route.abort('failed')
                    else:
                        await route.fulfill(response=response)
                    route_finished.set()
                else:
                    await route.continue_()

            await context.route('**/*', network)
            await context.add_cookies([{'name': auth.SESSION_COOKIE, 'value': 'group-test', 'url': base}])
            page = await context.new_page()
            page.set_default_timeout(5000)
            assert (await page.goto(str(server.make_url('/api/web-pages/ninja3')))).status == 200
            await page.select_option('#bot', 'bot-a')
            entry = page.get_by_role('button', name='同步密码', exact=True)
            await entry.click()
            form = page.locator('#sync-password-form')
            field = form.get_by_label('游戏里已改好的密码')
            await field.fill(password)
            if case == 'rebound':
                # An authenticated editor in a different tab rebinds the already selected row.
                updated = await host.ninja_api('PATCH', f'accounts/{host.account["id"]}', {
                    'login': 'fixture-rebound-login', 'password': 'fixture-rebound-password',
                })
                assert updated[0] == 200
            await form.get_by_role('button', name='保存', exact=True).click()
            feedback = page.locator('#sync-password-status')
            if case in {'conflict', 'rebound'}:
                await expect(feedback).to_contain_text('改密任务' if case == 'conflict' else '刚被更新')
                assert patch_statuses == [409]
            elif case == 'rejected':
                await expect(feedback).to_contain_text('请检查密码是否为空或过长')
                await expect(form).to_be_visible()
                assert patch_statuses == [422]
            else:
                await expect(feedback).to_contain_text('无法确认是否已保存')
                await expect(feedback).not_to_contain_text('fixture-new-password')
                assert patch_statuses == [200]
                if case == 'timeout':
                    timeout_seen.set()
                    await asyncio.wait_for(route_finished.wait(), 5)
            if case != 'rejected':
                await expect(form).to_be_hidden()
                await expect(field).to_have_value('')
        finally:
            timeout_seen.set()
            await browser.close()

    expected = {'conflict': OLD, 'rejected': OLD, 'rebound': 'fixture-rebound-password'}.get(case, password)
    assert (await host.ninja().store.get('bot-a', 'accounts', host.account['id']))['password'] == expected
    assert host.center.changes == 0
    if case == 'conflict':
        assert len(host.center.requests) == 1
        assert [record['id'] for record in await host.tasks.list('bot-a')] == [task['id']]
    else:
        assert not host.center.requests and await host.tasks.list('bot-a') == []
