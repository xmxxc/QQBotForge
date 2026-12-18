"""Local-only synchronization through the real event dispatcher and Web route."""

import asyncio
import logging
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from account_host import account_host as account_host  # noqa: F401
from test_access_control import access_host as access_host  # noqa: F401
from test_access_control import lifecycle_done
from test_ninja3 import SECRET
from test_ninja3 import ninja as ninja  # noqa: F401
from test_ninja3_group_admin import BOT, FIRST, GROUP, MEMBER, OWNER, role, toggle
from test_ninja3_group_admin import configured as configured  # noqa: F401
from test_owner_menu import assert_ninja_home, button
from test_owner_menu import menu as menu  # noqa: F401

from core.base.config import cfg
from core.message.event import Event
from core.message.sender import MessageSender
from core.network.websocket import WSClient
from core.storage.log import LogService
from web.tools._database import browser

NEW = 'SYNTHETIC_SYNC_215_5b876'
UPDATED = '已更新机器人保存的密码，未验证游戏密码'
ids = count()


@pytest.fixture(autouse=True)
def log_stub(ninja):
    log = ninja.application.get_bot(BOT).log_service
    log.remember_sensitive_references = Mock()
    log.wakeup_update = AsyncMock()


async def input_event(host, raw, *, user=OWNER, group='', event_type=None, mentioned=False, websocket=None):
    payload = {
        't': event_type or ('GROUP_AT_MESSAGE_CREATE' if group else 'C2C_MESSAGE_CREATE'),
        'd': {
            'id': f'sync-{next(ids)}', 'content': raw, 'group_openid': group,
            'author': {'id': user, 'member_openid': user, 'user_openid': user},
            'mentions': [{'id': 'BOT', 'is_you': True, 'bot': True}] if mentioned else [],
        },
    }
    if websocket is not None:
        await websocket._on_dispatch(payload)
        await asyncio.wait_for(websocket._event_queue.join(), timeout=2)
        return
    event = Event.from_websocket(BOT, payload)
    host.application._prepare_event(event)
    await host.application._on_event(event)
    return event


async def web_sync(host, token, password):
    response = await host.http.patch(
        '/api/ext/ninja3/accounts/' + host.primary['id'], params={'bot': BOT}, json={'password': password},
        headers={'Cookie': 'elaina_session=group-test', 'X-Ninja3-Account-Target': token},
    )
    return response.status


async def saved(host):
    return await host.ninja().store.get(BOT, 'accounts', host.primary['id'])


@pytest.mark.parametrize('user,group,mention', [(OWNER, '', ''), (OWNER, GROUP, '<@BOT> '), (FIRST, GROUP, '@Bot ')])
async def test_sync_from_qq(configured, monkeypatch, user, group, mention):
    host = configured
    change, verify = AsyncMock(), AsyncMock()
    monkeypatch.setattr(host.ninja().password_tasks, 'protocol', change)
    monkeypatch.setattr(host.ninja().password_tasks, 'verifier', verify)
    if user == FIRST:
        assert '无可同步的账号' in (await host.say('忍3同步密码', user=FIRST))[0]
        await role(host)
    host.sender.messages.clear()
    await host.event('忍3同步密码', user=user, group=group)
    assert not any('fake-login' in message or SECRET in message for message in host.texts())
    select = button(host, '账号A')
    await host.click(select, user=MEMBER, group=group)
    assert host.texts() == ['同步已失效，请重新选择账号']
    await host.click(select, user=user, group=group)
    prompt, = host.texts()
    assert ('群里所有人都能看到' in prompt) == bool(group)
    await input_event(host, f'{mention}同步口令 {NEW}', user=user, group=group)
    confirmed = button(host, '确认同步')
    assert NEW not in str((host.texts(), host.sender.keyboards))
    assert (await saved(host))['password'] == SECRET
    for other_user, other_group, other_bot in (
        (MEMBER, group, BOT), (user, 'group-b', BOT), ('owner-b', group, 'bot-b'),
    ):
        await host.click(confirmed, user=other_user, group=other_group, bot=other_bot)
        assert UPDATED not in host.texts()
        assert (await saved(host))['password'] == SECRET
    await host.click(confirmed, user=user, group=group)
    assert host.texts() == [UPDATED]
    assert (await saved(host))['password'] == NEW
    await host.click(confirmed, user=user, group=group)
    assert host.texts() == ['同步已失效，请重新选择账号']
    change.assert_not_awaited()
    verify.assert_not_awaited()


@pytest.mark.parametrize('change', ['cancel', 'save', 'rebind', 'switch', 'stale_directory'])
async def test_admin_menu_sync_uses_original_group_plan(configured, monkeypatch, change):
    host = configured
    game = AsyncMock()
    monkeypatch.setattr(host.ninja().password_tasks, 'protocol', game)
    await role(host)
    first, = await host.say('', user=FIRST, event_type='GROUP_MESSAGE_CREATE')
    assert first.startswith('忍3 · 管理员菜单')
    await host.click(button(host, '同步密码'), user=FIRST, group=GROUP)
    assert '请选择本群账号' in str(host.texts())
    selection = button(host, '账号A')
    if change == 'stale_directory':
        assert (await host.ninja_api('PATCH', 'accounts/' + host.primary['id'], {'login': 'synthetic-rebound'}))[0] == 200
    await host.click(selection, user=FIRST, group=GROUP)
    if change == 'stale_directory':
        assert '重新打开管理员菜单' in str(host.texts())
        assert (await saved(host))['password'] == SECRET
        return
    assert '群里所有人都能看到' in str(host.texts())
    await input_event(host, f'<@BOT> 同步口令 {NEW}', user=FIRST, group=GROUP, mentioned=True)
    token = button(host, '取消' if change == 'cancel' else '确认同步')
    assert (await saved(host))['password'] == SECRET
    if change == 'rebind':
        assert (await host.ninja_api('PATCH', 'accounts/' + host.primary['id'], {'login': 'synthetic-rebound'}))[0] == 200
    elif change == 'switch':
        await toggle(host, 'sync', False)
        await toggle(host, 'sync', True)
    host.texts()
    await host.click(token, user=FIRST, group=GROUP)
    replies = host.texts()
    if change in {'cancel', 'save'}:
        assert replies[0] == (UPDATED if change == 'save' else '已取消同步密码')
        assert replies[1].startswith('忍3 · 管理员菜单')
    else:
        assert replies == ['同步已失效，请重新选择账号']
    assert (await saved(host))['password'] == (NEW if change == 'save' else SECRET)
    assert NEW not in str((replies, host.sender.keyboards))
    game.assert_not_awaited()


async def test_admin_named_shortcut_and_alias_share_group_authority(configured):
    host = configured
    await role(host)
    assert await host.say('账号A', user=FIRST) == ['你暂无查询权限，已记录给主人']
    assert not await host.say('没有此账号', user=FIRST)
    await host.say('授权', user=OWNER, mentions=[FIRST])
    assert await host.say('账号A', user=FIRST, event_type='GROUP_MESSAGE_CREATE') == ['名称：账号A', 'fake-login', SECRET]
    await toggle(host, 'sync', False)
    assert '未开放该管理权限' in str(await host.say('同步密码 账号A', user=FIRST))
    await toggle(host, 'sync', True)
    prompt, = await host.say('同步密码 账号A', user=FIRST, event_type='GROUP_MESSAGE_CREATE')
    assert '群里所有人都能看到' in prompt
    await input_event(host, f'同步口令 {NEW}', user=FIRST, group=GROUP, mentioned=True, event_type='GROUP_MESSAGE_CREATE')
    confirmed = button(host, '确认同步')
    assert '仅更新机器人保存的密码' in str(host.texts())
    await host.click(confirmed, user=FIRST, group=GROUP)
    receipt, menu = host.texts()
    assert receipt == UPDATED and menu.startswith('忍3 · 管理员菜单')
    assert (await saved(host))['password'] == NEW


@pytest.mark.parametrize('entry', ['home', 'details', 'shortcut'])
async def test_owner_sync_returns_to_scoped_page(menu, monkeypatch, entry):
    host = menu
    host.primary = await host.setup()
    await host.state.confirm_member(BOT, GROUP, OWNER, evidence='synthetic owner verification')
    await host.state.refresh(BOT, GROUP)
    game = AsyncMock()
    monkeypatch.setattr(host.ninja().password_tasks, 'protocol', game)
    first, = await host.say('忍3', user=OWNER)
    assert first.startswith('忍3管理')
    assert_ninja_home(host, active=False)
    if entry == 'details':
        await host.click(button(host, '账号详情'), user=OWNER, group=GROUP)
        await host.click(button(host, '账号A'), user=OWNER, group=GROUP)
    if entry == 'shortcut':
        prompt, = await host.say('同步密码 账号A', user=OWNER)
    else:
        await host.click(button(host, '同步密码'), user=OWNER, group=GROUP)
        if entry == 'home':
            await host.click(button(host, '账号A'), user=OWNER, group=GROUP)
        prompt = host.texts()[-1]
    assert '群里所有人都能看到' in prompt
    await input_event(host, f'同步口令 {NEW}', group=GROUP)
    await host.click(button(host, '取消' if entry == 'home' else '确认同步'), user=OWNER, group=GROUP)
    replies = host.texts()
    assert (await saved(host))['password'] == (SECRET if entry == 'home' else NEW)
    assert replies[-1].startswith('账号A' if entry == 'details' else '忍3管理')
    if entry != 'details':
        assert_ninja_home(host, active=False)
    else:
        assert '最近改密' in replies[-1]
    assert NEW not in str((replies, host.sender.keyboards))
    game.assert_not_awaited()


async def test_detail_guard_rechecks_emergency_inside_save(menu, monkeypatch):
    host = menu
    host.primary = await host.setup()
    await host.event('账号详情 账号A', user=OWNER)
    await host.click(button(host, '同步密码'), user=OWNER)
    await input_event(host, f'同步口令 {NEW}')
    confirmed = button(host, '确认同步')
    ninja = host.ninja()
    original_save = ninja.store._sync_password

    async def paused_at_save(*args, **kwargs):
        monkeypatch.setattr(ninja.emergency, 'current', lambda *_: False)
        return await original_save(*args, **kwargs)

    monkeypatch.setattr(ninja.store, '_sync_password', paused_at_save)
    await host.click(confirmed, user=OWNER)
    assert host.texts()[-1] == '同步已失效，请重新选择账号'
    assert (await saved(host))['password'] == SECRET


async def ready(host, *, user=OWNER, group='', password=NEW):
    await host.event('忍3同步密码 账号A', user=user, group=group)
    await input_event(host, f'同步口令 {password}', user=user, group=group)
    return button(host, '确认同步')


@pytest.mark.parametrize('change', ['cancel', 'expiry', 'reload', 'reselect', 'switch', 'retire', 'rejoin', 'rebind', 'rename_back', 'task'])
async def test_old_confirm_does_not_write(configured, change):
    host = configured
    user, group = (FIRST, GROUP) if change in {'switch', 'retire', 'rejoin'} else (OWNER, '')
    if group:
        await role(host)
    now = [1000]
    host.ninja().clock = lambda: now[0]
    token = await ready(host, user=user, group=group)
    key = (BOT, group, user)
    pending = host.ninja().password_sync.sessions[key]
    if change == 'cancel':
        await host.click(button(host, '取消'), user=user, group=group)
    elif change == 'expiry':
        now[0] += 300
    elif change == 'reload':
        await host.plugins.reload('ninja3')
    elif change == 'reselect':
        await host.event('忍3同步密码 账号A', user=user, group=group)
    elif change == 'switch':
        await toggle(host, 'sync', False)
        assert pending.password is None
        await toggle(host, 'sync', True)
    elif change == 'retire':
        host.texts()
        await role(host, grant=False)
        assert pending.password is None
        await role(host)
    elif change == 'rejoin':
        host.lifecycle('GROUP_MEMBER_REMOVE', sequence=2, timestamp=1000, member=FIRST)
        await lifecycle_done(host, 2)
        assert pending.password is None
        host.lifecycle('GROUP_MEMBER_ADD', sequence=3, timestamp=1001, member=FIRST)
        await lifecycle_done(host, 3)
        await host.state.confirm_member(BOT, GROUP, FIRST, evidence='synthetic rejoin')
        host.texts()
        await role(host)
    elif change == 'rebind':
        assert (await host.ninja_api('PATCH', 'accounts/' + host.primary['id'], {'login': 'fake-rebound'}))[0] == 200
    elif change == 'rename_back':
        path = 'accounts/' + host.primary['id']
        for name in ('临时别名', '账号A'):
            assert (await host.ninja_api('PATCH', path, {'name': name}))[0] == 200
    else:
        store = host.ninja().store
        await store.atomic(lambda conn: conn.execute(
            'INSERT INTO ninja3_password_tasks (bot,id,account,active,payload) VALUES (?,?,?,?,?)',
            (BOT, 'synthetic-active', host.primary['id'], 1, '{}'),
        ))
    await host.click(token, user=user, group=group)
    assert host.texts()[-1] == '同步已失效，请重新选择账号'
    assert pending.password is None
    assert (await saved(host))['password'] == SECRET


async def test_web_qq_concurrency_and_shared_scope(configured):
    host = configured
    key = host.primary['id']
    assert (await host.ninja_api('POST', 'groups', {'group': 'shared-secret-group', 'enabled': True}))[0] == 200
    assert (await host.ninja_api('PATCH', 'accounts/' + key, {'open_groups': [GROUP, 'shared-secret-group']}))[0] == 200
    before = await saved(host)
    web_target = (await host.ninja_api())[1]['data'][0]['sync_target']
    store = host.ninja().store
    await store.put(BOT, 'password_rotation', key, {'pending': {'id': 'obsolete'}, 'inflight': {'id': 'obsolete'}, 'settings': {'timezone': 'UTC'}})
    first = await ready(host, group=GROUP)
    assert '同步后，其他开放群也会查到更新后的密码' in str(host.sender.messages)
    assert 'shared-secret-group' not in str(host.sender.messages)
    second = await ready(host, password='fake-other-qq')
    host.sender.messages.clear()
    status, _, _ = await asyncio.gather(
        web_sync(host, web_target, 'fake-web-winner'),
        host.click(first, user=OWNER, group=GROUP),
        host.click(second, user=OWNER),
    )
    responses = host.texts()
    assert responses.count(UPDATED) == (0 if status == 200 else 1)
    assert status in (200, 409)
    after = await saved(host)
    assert after['password'] in {NEW, 'fake-other-qq', 'fake-web-winner'}
    for field in before.keys() - {'password', 'password_version'}:
        assert after[field] == before[field]
    assert await store.get(BOT, 'password_rotation', key) == {'settings': {'timezone': 'UTC'}}
    assert await web_sync(host, web_target, 'fake-stale-web') == 409


@pytest.mark.parametrize('record_raw', [True, False])
async def test_reserved_input_and_new_password_reply_redact(configured, tmp_path, monkeypatch, caplog, record_raw):
    host = configured
    app = host.application
    bot = app.get_bot(BOT)
    store = LogService(str(tmp_path / 'data' / cfg.get('settings', 'logging.dir', 'log')), BOT, retention_days=0)
    monkeypatch.setattr(browser, '_base_dir', str(tmp_path))
    monkeypatch.setattr(bot, 'log_service', store)
    monkeypatch.setattr(app, '_web_log_cb', Mock())
    original = cfg.get

    def get(section, key=None, default=None):
        if (section, key) == ('settings', 'logging.record_raw_message'):
            return record_raw
        return original(section, key, default)

    monkeypatch.setattr(cfg, 'get', get)
    broad_hook = AsyncMock(side_effect=lambda value: value)
    app.hook_manager.register('before_event', broad_hook)
    websocket = WSClient(BOT, Mock(), app._on_event, ack_interaction=AsyncMock(), on_event_received=app._prepare_event)
    try:
        await store.start()
        with caplog.at_level(logging.DEBUG):
            await input_event(host, f'<@BOT> 同步口令 {NEW}', group=GROUP, websocket=websocket)
        pending, = host.texts()
        assert '重新选择' in pending
        await host.event('忍3同步密码 账号A', group=GROUP)
        await input_event(host, f'同步口令:{NEW}', group=GROUP)
        await input_event(host, f'同步口令 {NEW}', group=GROUP, event_type='GROUP_MESSAGE_CREATE', mentioned=True)
        assert NEW not in repr(host.ninja().password_sync.sessions)
        await host.click(button(host, '确认同步'), user=OWNER, group=GROUP)
        assert (await saved(host))['password'] == NEW
        await host.say('授权', user=OWNER, mentions=[FIRST])
        sender = MessageSender(SimpleNamespace(appid=BOT))
        sender.bind_instance(log_service=store)
        sender._web_log_cb = app._web_log_cb
        transport = AsyncMock(return_value=(True, {'id': 'saved-password-reply'}))
        monkeypatch.setattr(MessageSender, 'post_json', transport)
        host.ninja().sender_provider = lambda _bot: sender
        await host.event('账号 账号A', user=FIRST, group=GROUP)
        assert any(
            call.args[1].get('content') == NEW for call in transport.await_args_list
        )
        host.ninja().clock = lambda: 1000
        await host.event('忍3同步密码 账号A', group=GROUP)
        host.ninja().clock = lambda: 1300
        await input_event(host, f'同步口令 {NEW}', group=GROUP)
        assert host.plugins.disable_plugin('ninja3')
        await input_event(host, f'同步口令 {NEW}')
        assert host.plugins.enable_plugin('ninja3')
        await host.plugins.unload('ninja3')
        with caplog.at_level(logging.DEBUG):
            await input_event(host, f'@Bot 同步口令 {NEW}', group=GROUP, websocket=websocket)
            await input_event(host, f'<@BOT> /同步口令 {NEW}', group=GROUP, websocket=websocket)
            await input_event(host, f'/同步口令 {NEW}', websocket=websocket)
        await host.event('ordinary sync-test message', group=GROUP)
        assert await store._flush_all()
        rows = store.query('message', 'SELECT * FROM log ORDER BY id')
        assert NEW not in repr(rows)
        export = await browser.handle_execute_sql(SimpleNamespace(json=AsyncMock(return_value={
            'path': store._resolve_db_path('message'), 'sql': 'SELECT * FROM log ORDER BY id',
        })))
        assert export.status == 200
        assert NEW not in export.text
        assert NEW not in repr(app._web_log_cb.call_args_list)
        assert NEW not in repr(broad_hook.call_args_list)
        assert NEW not in repr(host.sender.messages)
        assert NEW not in caplog.text
        ordinary = next(row for row in rows if row['content'] == 'ordinary sync-test message')
        assert bool(ordinary['raw_message']) is record_raw
        redacted = [row for row in rows if row['content'] == '[敏感消息]']
        assert len(redacted) >= 7 and not any(row['raw_message'] for row in redacted)
    finally:
        await websocket.close()
        await store.shutdown()


async def test_admin_sync_confirmation_shows_shared_account_count(configured):
    host = configured
    await role(host)
    other = 'synthetic-other-group'
    assert (await host.ninja_api('POST', 'groups', {'group': other, 'enabled': True}))[0] == 200
    path = f'accounts/{host.primary["id"]}'
    assert (await host.ninja_api('PATCH', path, {'open_groups': [GROUP, other]}))[0] == 200

    await ready(host, user=FIRST, group=GROUP)
    confirmation = str(host.texts())
    assert '1 个共享账号' in confirmation
    assert other not in confirmation and NEW not in confirmation and SECRET not in confirmation


async def test_slash_sync_uses_the_bound_session(configured):
    host = configured
    prompt, = await host.say('/忍3同步密码 账号A', user=OWNER)
    assert '同步口令' in prompt
    await input_event(host, f'<@BOT> /同步口令 {NEW}', group=GROUP)
    confirmation = button(host, '确认同步')
    assert (await saved(host))['password'] == SECRET
    await host.click(confirmation, user=OWNER, group=GROUP)
    assert (await saved(host))['password'] == NEW
