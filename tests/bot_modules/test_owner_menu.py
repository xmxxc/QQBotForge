"""Owner menu through real Event parsing, module hooks and temporary stores."""
import asyncio
import re
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from account_host import account_host as account_host  # noqa: F401
from test_access_control import access_host as access_host  # noqa: F401
from test_ninja3 import ninja as ninja  # noqa: F401
from test_ninja3_password_tasks import changing as changing  # noqa: F401
from test_ninja3_password_tasks import forbid_game_network as forbid_game_network  # noqa: F401

from core.message.keyboard import build_keyboard
from plugins.ninja3.storage import ROTATION_COLLECTION

ROOT = Path(__file__).absolute().parents[2]


@pytest.fixture
async def menu(ninja):
    h = ninja
    if (ROOT / 'modules/owner_menu').exists():
        shutil.copytree(ROOT / 'modules/owner_menu', Path(h.modules._dir) / 'owner_menu')
        h.modules.discover_module('owner_menu')
        assert await h.modules.enable('owner_menu', _skip_deps=True, _persist=False)
    h.menu = lambda: h.modules.get('owner_menu')
    return h


def button(h, text):
    return next(b['data'] for row in h.sender.keyboards[-1] for b in row if b['text'] == text)


def assert_ninja_home(h, *, active):
    toggle = '退出全局紧急模式' if active else '开启全局紧急模式'
    assert [[b['text'] for b in row] for row in h.sender.keyboards[-1]] == [
        ['单账号改密', '批量改密'],
        ['自动改密', '同步密码'],
        ['账号详情', '改密记录'],
        [toggle],
        ['群设置', '返回'],
    ]


def assert_button_permissions(buttons, expected):
    rows = build_keyboard(buttons, 'bot-a')['content']['rows']
    permissions = [button['action']['permission'] for row in rows for button in row['buttons']]
    assert permissions and all(permission == expected for permission in permissions)


@pytest.mark.parametrize('entry', ['主人菜单', '主人命令'])
async def test_entry_and_actor_channel(menu, entry):
    h = menu
    assert await h.say(entry, user='MEMBERA') == ['仅主人可用']
    assert '主人菜单' in str(await h.say(entry, user='owner-a'))
    assert_button_permissions(h.sender.keyboards[-1], {'type': 0, 'specify_user_ids': ['owner-a']})
    data = button(h, '群状态')
    await h.click(data, user='MEMBERA', group='group-a')
    assert h.texts() == ['仅主人可用']
    await h.event(entry, user='owner-a')
    assert '主人菜单 · 请选择群' in str(h.texts())
    assert_button_permissions(h.sender.keyboards[-1], {'type': 2})


async def press(h, label, *, group='group-a', user='owner-a'):
    await h.click(button(h, label), user=user, group=group)
    return h.texts()


async def private_group(h):
    await h.event('主人菜单', user='owner-a')
    h.texts()
    await press(h, '未知群（…up-a）', group='')


async def rotation_accounts(h, *, group):
    await h.say('主人菜单', user='owner-a', group=group or 'group-a')
    if not group:
        await private_group(h)
    await press(h, '忍3管理', group=group)
    return await press(h, '自动改密', group=group)


@pytest.mark.parametrize('callback', ['initiator', 'other_owner', 'removed_owner', 'other_bot', 'group'])
async def test_private_rotation_entry_without_known_groups(menu, monkeypatch, callback):
    from core.base.config import cfg

    h = menu
    status, account = await h.ninja_api('POST', 'accounts', {
        'name': '无群账号', 'login': 'fake-private-login', 'password': 'fake-private-password', 'enabled': True,
    })
    assert status == 201
    await h.setup(bot='bot-b', group='group-b', name='其他 Bot 的账号')
    assert (await h.state.snapshot('bot-a'))['groups'] == []
    await h.event('主人菜单', user='owner-a')
    assert '主人菜单' in str(h.texts())
    shortcut = button(h, '忍3管理')

    user, bot, group = 'owner-a', 'bot-a', ''
    if callback == 'other_owner':
        user = 'another-owner'
        monkeypatch.setitem(cfg.get_bot_config(bot), 'owner_ids', ['owner-a', user])
    elif callback == 'removed_owner':
        monkeypatch.setitem(cfg.get_bot_config(bot), 'owner_ids', ['another-owner'])
    elif callback == 'other_bot':
        bot = 'bot-b'
        monkeypatch.setitem(cfg.get_bot_config(bot), 'owner_ids', ['owner-a'])
    elif callback == 'group':
        group = 'group-b'
    await h.click(shortcut, user=user, bot=bot, group=group)
    messages = str(h.texts())
    path = f'accounts/{account["data"]["id"]}/rotation'
    if callback != 'initiator':
        assert '仅主人可用' in messages or '不匹配' in messages
        assert '无群账号' not in messages and '其他 Bot 的账号' not in messages
        assert not (await h.ninja_api('GET', path))[1]['data']['after_query_enabled']
        return
    messages = str(await press(h, '自动改密', group=''))
    assert '无群账号' in messages and '其他 Bot 的账号' not in messages
    await press(h, '选择 1', group='')
    assert '设置已保存' in str(await press(h, '开启查密后延时改密', group=''))
    assert (await h.ninja_api('GET', path))[1]['data']['after_query_enabled']
    await press(h, '返回', group='')
    assert '忍3' in str(await press(h, '返回', group=''))
    assert '主人菜单' in str(await press(h, '返回', group=''))


@pytest.mark.parametrize('group', ['', 'group-a'])
async def test_rotation_keyboard_client_compatibility_on_the_wire(menu, monkeypatch, group):
    from core.message.sender import MessageSender

    h = menu
    account = await h.setup(login='fake-wire-login', password='fake-wire-password')
    await rotation_accounts(h, group=group)
    wire = []
    sender = MessageSender(SimpleNamespace(appid='bot-a'))

    async def capture(self, endpoint, event, payload, content, auto_delete_time, *, send_check=None, sensitive=False):
        assert send_check()
        wire.append((endpoint, payload))
        return {'id': 'fixture-reply'}

    monkeypatch.setattr(MessageSender, '_reply_send', capture)
    monkeypatch.setattr(h.sender, 'reply', sender.reply)
    await h.click(button(h, '选择 1'), user='owner-a', group=group)
    [message] = wire
    endpoint, payload = message
    assert endpoint == ('/v2/groups/group-a/messages' if group else '/v2/users/owner-a/messages')
    assert payload['msg_type'] == 2
    buttons = [btn for row in payload['keyboard']['content']['rows'] for btn in row['buttons']]
    permission = {'type': 0, 'specify_user_ids': ['owner-a']} if group else {'type': 2}
    assert buttons and all(
        b['action']['type'] == 1 and b['action']['permission'] == permission and b['action'].get('unsupport_tips')
        for b in buttons
    )
    assert all(value not in str(payload) for value in (account['id'], 'fake-wire-login', 'fake-wire-password'))


@pytest.mark.parametrize('group', ['', 'group-a'])
async def test_account_rotation_switches_and_qq_button_format(menu, group):
    h = menu
    account = await h.setup(login='fake-rotation-login', password='fake-rotation-password')
    second = await h.setup(name='账号B')
    await h.setup(bot='bot-b', group='group-b', name='另一个 Bot 的账号')
    path = f'accounts/{account["id"]}/rotation'
    assert (await h.ninja_api('GET', path))[1]['data']['cron_enabled'] is False

    messages = await rotation_accounts(h, group=group)
    assert '另一个 Bot 的账号' not in str(messages)
    assert '账号A' in str(messages) and '账号B' in str(messages)
    messages += await press(h, '选择 1', group=group)
    assert '定时改密：关闭（每周五 03:00，北京时间）' in str(messages) and '查密后延时改密：关闭' in str(messages)
    buttons = h.sender.keyboards[-1]
    assert_button_permissions(buttons, {'type': 0, 'specify_user_ids': ['owner-a']} if group else {'type': 2})
    wire = build_keyboard(buttons, 'bot-a')['content']['rows']
    for row in wire:
        for entry in row['buttons']:
            assert entry['action']['type'] == 1
            assert re.fullmatch(r'om:[0-9a-f]{32}:[0-9]{1,2}', entry['action']['data'])

    turn_on = button(h, '开启定时改密')
    messages += await press(h, '开启定时改密', group=group)
    assert '定时改密：开启（每周五 03:00，北京时间）' in str(messages)
    assert (await h.ninja_api('GET', path))[1]['data']['cron_enabled'] is True
    store = h.ninja().store
    enabled = await store.get('bot-a', ROTATION_COLLECTION, account['id'])
    assert enabled['settings'] == {'cron_enabled': True, 'cron': '0 3 * * 5'}
    await h.click(turn_on, user='owner-a', group=group)
    assert await store.get('bot-a', ROTATION_COLLECTION, account['id']) == enabled
    messages += await press(h, '关闭定时改密', group=group)
    disabled = await store.get('bot-a', ROTATION_COLLECTION, account['id'])
    assert disabled['settings'] == {'cron_enabled': False, 'cron': '0 3 * * 5'}
    assert (await h.ninja_api('PATCH', path, {'cron': '0 4 * * *', 'timezone': 'UTC', 'delay_minutes': 37}))[0] == 200
    await press(h, '返回', group=group)
    messages += await press(h, '选择 1', group=group)
    assert '定时改密：关闭（0 4 * * *，UTC）' in str(messages)
    messages += await press(h, '开启定时改密', group=group)
    messages += await press(h, '开启查密后延时改密', group=group)
    messages += await press(h, '关闭定时改密', group=group)
    assert (await h.ninja_api('GET', path))[1]['data'] == {
        'cron_enabled': False, 'cron': '0 4 * * *', 'timezone': 'UTC',
        'after_query_enabled': True, 'delay_minutes': 37, 'pending_at': None,
    }
    messages += await press(h, '关闭查密后延时改密', group=group)
    assert (await h.ninja_api('GET', path))[1]['data']['after_query_enabled'] is False
    other = (await h.ninja_api('GET', f'accounts/{second["id"]}/rotation'))[1]['data']
    assert not other['cron_enabled'] and not other['after_query_enabled']
    for value in ('fake-rotation-login', 'fake-rotation-password', account['id']):
        assert value not in str((messages, h.sender.keyboards))


async def test_account_rotation_switch_merges_with_concurrent_web_patch(menu):
    h = menu
    account = await h.setup()
    path = f'accounts/{account["id"]}/rotation'
    await h.ninja_api('PATCH', path, {'cron': '0 4 * * *'})
    await rotation_accounts(h, group='')
    await press(h, '选择 1', group='')
    turn_on = button(h, '开启定时改密')

    updated, _ = await asyncio.gather(
        h.ninja_api('PATCH', path, {'delay_minutes': 31, 'after_query_enabled': True}),
        h.click(turn_on, user='owner-a'),
    )
    assert updated[0] == 200
    assert (await h.ninja_api('GET', path))[1]['data'] == {
        'cron_enabled': True, 'cron': '0 4 * * *', 'timezone': 'Asia/Shanghai',
        'after_query_enabled': True, 'delay_minutes': 31, 'pending_at': None,
    }
    assert (await h.ninja_api('PATCH', path, {'cron_enabled': False}))[0] == 200
    await h.click(turn_on, user='owner-a')
    assert (await h.ninja_api('GET', path))[1]['data']['cron_enabled'] is True


@pytest.mark.parametrize('changes', [{'cron': '30 6 * * *'}, {'timezone': 'Asia/Tokyo'}])
async def test_rotation_activation_rejects_a_schedule_changed_in_web(menu, changes):
    h = menu
    account = await h.setup()
    path = f'accounts/{account["id"]}/rotation'
    await rotation_accounts(h, group='')
    await press(h, '选择 1', group='')
    turn_on = button(h, '开启定时改密')
    assert (await h.ninja_api('PATCH', path, changes))[0] == 200
    await h.click(turn_on, user='owner-a')
    assert '请重新选择账号' in str(h.texts())
    assert not (await h.ninja_api('GET', path))[1]['data']['cron_enabled']


async def test_rotation_menu_shows_invalid_schedule_and_refuses_to_enable(menu):
    h = menu
    account = await h.setup()
    original = {'settings': {'cron_enabled': False, 'cron': '@daily', 'timezone': 'Asia/Tokyo', 'delay_minutes': 42}}
    await h.ninja().store.put('bot-a', ROTATION_COLLECTION, account['id'], original)
    await rotation_accounts(h, group='')
    shown = str(await press(h, '选择 1', group=''))
    assert '定时改密：关闭（@daily，Asia/Tokyo）' in shown and '检查定时改密设置' in shown
    clicked = str(await press(h, '开启定时改密', group=''))
    assert '检查定时改密设置' in clicked and '设置已保存' not in clicked
    assert await h.ninja().store.get('bot-a', ROTATION_COLLECTION, account['id']) == original


@pytest.mark.parametrize('change', ['other_owner', 'removed_owner', 'other_bot', 'other_group', 'other_scene', 'disabled', 'deleted'])
async def test_account_rotation_rejects_wrong_callback_or_changed_account(menu, monkeypatch, change):
    from core.base.config import cfg

    h = menu
    account = await h.setup()
    account_path = f'accounts/{account["id"]}'
    await rotation_accounts(h, group='group-a')
    await press(h, '选择 1')
    turn_on = button(h, '开启查密后延时改密')

    user, group, bot = 'owner-a', 'group-a', 'bot-a'
    if change == 'other_owner':
        user = 'second-owner'
        monkeypatch.setitem(cfg.get_bot_config(bot), 'owner_ids', ['owner-a', user])
    elif change == 'removed_owner':
        monkeypatch.setitem(cfg.get_bot_config(bot), 'owner_ids', [])
    elif change == 'other_bot':
        user, bot = 'owner-b', 'bot-b'
    elif change in {'other_group', 'other_scene'}:
        group = 'group-b' if change == 'other_group' else ''
    elif change == 'disabled':
        assert (await h.ninja_api('PATCH', account_path, {'enabled': False}))[0] == 200
    else:
        assert (await h.ninja_api('DELETE', account_path))[0] == 200

    await h.click(turn_on, user=user, group=group, bot=bot)
    response = str(h.texts())
    assert any(reason in response for reason in ('仅主人可用', '不匹配', '账号已停用', '账号不存在'))
    assert '设置已保存' not in response
    status, state = await h.ninja_api('GET', account_path + '/rotation')
    if change == 'deleted':
        assert status == 404
    else:
        assert status == 200 and not state['data']['after_query_enabled']


@pytest.mark.parametrize('restore_login', [False, True])
async def test_rotation_card_rejects_rebinding_and_can_be_refreshed(menu, restore_login):
    h = menu
    account = await h.setup()
    path = f'accounts/{account["id"]}'
    await rotation_accounts(h, group='')
    await press(h, '选择 1', group='')
    old_button = button(h, '开启查密后延时改密')

    assert (await h.ninja_api('PATCH', path, {'name': '换绑账号', 'login': 'fake-replacement', 'password': 'fake-replacement-password'}))[0] == 200
    if restore_login:
        assert (await h.ninja_api('PATCH', path, {'login': account['login']}))[0] == 200
    await h.click(old_button, user='owner-a')
    assert '菜单状态已变化' in str(h.texts())
    assert not (await h.ninja_api('GET', path + '/rotation'))[1]['data']['after_query_enabled']

    await press(h, '打开新菜单', group='')
    await press(h, '未知群（…up-a）', group='')
    await press(h, '忍3管理', group='')
    await press(h, '自动改密', group='')
    assert '换绑账号' in str(await press(h, '选择 1', group=''))
    assert '设置已保存' in str(await press(h, '开启查密后延时改密', group=''))
    assert (await h.ninja_api('GET', path + '/rotation'))[1]['data']['after_query_enabled']


async def test_rotation_write_button_without_identity_binding_requires_new_card(menu):
    h = menu
    account = await h.setup()
    await rotation_accounts(h, group='')
    _, rows, _, _ = await h.menu().card('bot-a', 'owner-a', '', 'group-a', '历史设置卡', [
        [('开启查密后延时改密', ('rotation_set', account['id'], 0, 'after_query_enabled', True))],
    ])
    await h.click(rows[0][0]['data'], user='owner-a')
    assert '菜单状态已变化' in str(h.texts())
    assert not (await h.ninja_api('GET', f'accounts/{account["id"]}/rotation'))[1]['data']['after_query_enabled']


async def test_rotation_card_created_before_schedule_display_cannot_enable(menu):
    from plugins.ninja3.password_tasks import account_digest

    h = menu
    account = await h.setup()
    await rotation_accounts(h, group='')
    _, rows, _, _ = await h.menu().card('bot-a', 'owner-a', '', 'group-a', '历史设置卡', [
        [('开启定时改密', ('rotation_set', account['id'], 0, 'cron_enabled', True, account_digest(account['id'])))],
    ])
    await h.click(rows[0][0]['data'], user='owner-a')
    assert '请重新选择账号' in str(h.texts())
    assert not (await h.ninja_api('GET', f'accounts/{account["id"]}/rotation'))[1]['data']['cron_enabled']


async def test_rotation_card_survives_password_change_and_non_identity_web_edits(menu, changing):
    h = changing
    path = f'accounts/{h.account["id"]}'
    await rotation_accounts(h, group='')
    await press(h, '选择 1', group='')
    old_button = button(h, '开启查密后延时改密')

    assert (await h.action(await h.select()))[0] == 200
    await h.finished()
    assert h.center.changes == 1
    assert (await h.ninja_api('PATCH', path, {
        'name': '新显示名称', 'description': '新说明', 'login': h.account['login'],
    }))[0] == 200
    assert (await h.ninja_api('PATCH', path + '/rotation', {'delay_minutes': 17}))[0] == 200
    await h.click(old_button, user='owner-a')
    assert '设置已保存' in str(h.texts())
    settings = (await h.ninja_api('GET', path + '/rotation'))[1]['data']
    assert settings['after_query_enabled'] and settings['delay_minutes'] == 17


@pytest.mark.parametrize('boundary', ['prepare', 'write'])
async def test_account_rotation_orders_owner_revocation_at_final_check(menu, monkeypatch, boundary):
    from core.base.config import cfg

    h = menu
    account = await h.setup()
    await rotation_accounts(h, group='')
    await press(h, '选择 1', group='')
    turn_on = button(h, '开启查密后延时改密')

    rotation = h.ninja().rotation
    step = '_update_settings' if boundary == 'prepare' else '_write'
    original = getattr(rotation, step)
    entered, release = threading.Event(), threading.Event()

    def pause(*args):
        entered.set()
        assert release.wait(5)
        return original(*args)

    with monkeypatch.context() as patch:
        patch.setattr(rotation, step, pause)
        click = asyncio.create_task(h.click(turn_on, user='owner-a'))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            patch.setitem(cfg.get_bot_config('bot-a'), 'owner_ids', [])
        finally:
            release.set()
            await click
    assert '设置已保存' not in str(h.texts())
    assert (await h.ninja_api('GET', f'accounts/{account["id"]}/rotation'))[1]['data']['after_query_enabled'] == (boundary == 'write')


async def members(h, count):
    await h.setup()
    await h.state.refresh('bot-a', 'group-a')
    for i in range(count):
        await h.state.confirm_member('bot-a', 'group-a', f'member-{i}', evidence='fake verification')
    assert await h.state.rebuild('bot-a')


@pytest.mark.parametrize('count', [0, 1, 4, 5, 8, 9])
async def test_pagination_four_rows_and_five_by_five(menu, count):
    h = menu
    await members(h, count)
    await private_group(h)
    await press(h, '授权管理', group='')
    texts = await press(h, '成员列表', group='')
    # Owners observed by messages may be recorded too; pagination always derives actual records.
    total = len(await h.menu().known('bot-a', 'group-a'))
    assert f'（{total} 人' in str(texts)
    seen = 0
    while True:
        rows = h.sender.keyboards[-1]
        assert len(rows) <= 5 and all(len(r) <= 5 for r in rows)
        assert len(rows)-1 <= 4
        seen += len(rows)-1
        if not any(b['text'] == '下一页' for r in rows for b in r):
            break
        await press(h, '下一页', group='')
    assert seen == total


@pytest.mark.parametrize('fault', ['other_owner', 'other_group', 'other_bot', 'removed', 'forged'])
async def test_token_binding_and_no_writes(menu, monkeypatch, fault):
    from core.base.config import cfg
    h = menu
    await h.say('主人菜单', user='owner-a')
    data = button(h, '群状态')
    if fault == 'other_owner':
        monkeypatch.setitem(cfg.get_bot_config('bot-a'), 'owner_ids', ['owner-a', 'owner-c'])
    if fault == 'removed':
        monkeypatch.setitem(cfg.get_bot_config('bot-a'), 'owner_ids', [])
    if fault == 'forged':
        data = 'om:' + '0'*32 + ':0'
    await h.click(data, user='owner-c' if fault == 'other_owner' else ('owner-b' if fault == 'other_bot' else 'owner-a'),
                  group='group-b' if fault == 'other_group' else 'group-a', bot='bot-b' if fault == 'other_bot' else 'bot-a')
    text = str(h.texts())
    assert ('不匹配' in text or '不可用' in text) if fault != 'removed' else True
    assert not h.menu().confirmations.pending


async def test_navigation_replay_reads_current_state(menu):
    h = menu
    await h.say('主人菜单', user='owner-a')
    data = button(h, '群状态')
    await h.click(data, user='owner-a', group='group-a')
    h.texts()
    await h.click(data, user='owner-a', group='group-a')
    scope = str(h.texts())
    assert '请确认记录中的' in scope and '一直在群' in scope and '已退群成员' in scope


@pytest.mark.parametrize('result,expected', [((True, {'id': 'fake'}), '已私聊发送'), ((False, {'code': 400}), '私聊不可用'), ((True, {}), '未确认送达'), (None, '私聊不可用')])
async def test_group_lists_private_delivery_and_safe_fallback(menu, monkeypatch, result, expected):
    h = menu
    await members(h, 5)
    if result is not None:
        await h.event('主人菜单', user='owner-a')
        h.texts()
    captured = []
    async def send(address, content, **kwargs):
        assert kwargs['send_check']()
        captured.append((address, content, kwargs['buttons']))
        return (*result, {})
    monkeypatch.setattr(h.sender, 'send_to_user', send)
    await h.say('主人菜单', user='owner-a')
    await press(h, '授权管理')
    replies = await press(h, '成员列表')
    assert expected in str(replies)
    assert 'member-' not in str(replies) and '未知成员' not in str(replies)
    if result is not None:
        assert captured and captured[0][0] == 'owner-a'
        assert all(len(row) <= 5 for row in captured[0][2])
        assert_button_permissions(captured[0][2], {'type': 2})
        if result[0]:
            h.sender.keyboards.append(captured[0][2])
            if any(b['text'] == '下一页' for row in captured[0][2] for b in row):
                assert '成员列表' in str(await press(h, '下一页', group=''))


@pytest.mark.parametrize('change', ['leave', 'rejoin', 'revoked'])
async def test_member_grant_card_never_reopens_a_departed_cycle_or_undoes_revocation(menu, change):
    from test_access_control import lifecycle_done

    h = menu
    await members(h, 1)
    await private_group(h)
    await press(h, '授权管理', group='')
    await press(h, '成员列表', group='')
    stale = button(h, '授权')
    if change == 'revoked':
        await h.access.manage_access('bot-a', 'ninja3', 'grant', function='query', group='group-a', member='member-0')
        await h.access.manage_access('bot-a', 'ninja3', 'revoke', function='query', group='group-a', member='member-0')
    else:
        h.lifecycle('GROUP_MEMBER_REMOVE', member='member-0', sequence=2, timestamp=1000)
        await lifecycle_done(h, 2)
        if change == 'rejoin':
            h.lifecycle('GROUP_MEMBER_ADD', member='member-0', sequence=3, timestamp=1001)
            await lifecycle_done(h, 3)
    before = await h.state.fact('bot-a', 'group-a', 'member-0')
    await h.click(stale, user='owner-a', group='')
    assert '名单状态已变化' in str(h.texts())
    if change == 'leave':
        await private_group(h)
        await press(h, '授权管理', group='')
        await press(h, '成员列表', group='')
        assert '已退群' in str(await press(h, '授权', group=''))
    assert (await h.state.fact('bot-a', 'group-a', 'member-0'))['member'] == before['member']
    assert not (await h.access.access_snapshot('bot-a', 'ninja3'))['grants']


async def test_private_business_group_authorization_and_confirmation(menu):
    h = menu
    await members(h, 1)
    await private_group(h)
    await press(h, '授权管理', group='')
    await press(h, '成员列表', group='')
    assert '已授权' in str(await press(h, '授权', group=''))
    snapshot = await h.access.access_snapshot('bot-a', 'ninja3')
    assert snapshot['grants'][0]['group'] == 'group-a'
    await private_group(h)
    await press(h, '授权管理', group='')
    await press(h, '成员列表', group='')
    await press(h, '拉黑', group='')
    data = button(h, '确认')
    assert_button_permissions(h.sender.keyboards[-1], {'type': 2})
    assert data.startswith('omc:')
    await h.click(data, user='MEMBERA')
    assert h.texts() == ['仅主人可用']
    await h.click(data, user='owner-a')
    assert '已拉黑' in str(h.texts())
    assert len((await h.access.access_snapshot('bot-a', 'ninja3'))['denies']) == 1
    await h.click(data, user='owner-a')
    assert '拒绝名单' in str(h.texts())
    assert len((await h.access.access_snapshot('bot-a', 'ninja3'))['denies']) == 1


async def test_private_pushed_unblock_button_requires_initiating_owner(menu, monkeypatch):
    from core.base.config import cfg

    h = menu
    await members(h, 1)
    await h.access.manage_access('bot-a', 'ninja3', 'deny', function='query', group='group-a', member='member-0')
    await h.event('主人菜单', user='owner-a')
    h.texts()

    async def send(address, content, *, buttons, send_check):
        assert address == 'owner-a' and send_check()
        assert '已拉黑（本群）' in content and '宽范围' not in content
        h.sender.keyboards.append(buttons)
        return True, {'id': 'fake-private-card'}, {}

    monkeypatch.setattr(h.sender, 'send_to_user', send)
    monkeypatch.setitem(cfg.get_bot_config('bot-a'), 'owner_ids', ['owner-a', 'owner-c'])
    await h.say('主人菜单', user='owner-a')
    await press(h, '授权管理')
    assert '已私聊发送' in str(await press(h, '拉黑列表'))
    assert_button_permissions(h.sender.keyboards[-1], {'type': 2})
    unblock = button(h, '1. 解除本群拉黑')

    await h.click(unblock, user='owner-c')
    assert '不匹配' in str(h.texts())
    assert_button_permissions(h.sender.keyboards[-1], {'type': 2})
    assert len((await h.access.access_snapshot('bot-a', 'ninja3'))['denies']) == 1

    await h.click(unblock, user='owner-a')
    assert '已解除' in str(h.texts())
    assert not (await h.access.access_snapshot('bot-a', 'ninja3'))['denies']


@pytest.mark.parametrize('scope', ['global', 'all_functions', 'function_group', 'all_members'])
async def test_broad_denial_lists_backend_guidance_instead_of_unblock(menu, scope):
    h = menu
    await members(h, 1)
    rule = {'group': 'group-a', 'member': 'member-0'}
    if scope == 'global':
        rule['group'] = ''
    elif scope == 'all_functions':
        rule['function_scope'] = {'kind': 'all'}
    elif scope == 'function_group':
        await h.access.manage_access('bot-a', 'ninja3', 'function_group', function='query', id='shared', functions=['query'])
        rule['function_scope'] = {'kind': 'group', 'id': 'shared'}
    else:
        rule['member'] = ''
    await h.access.manage_access('bot-a', 'ninja3', 'deny', function='query', **rule)
    await private_group(h)
    await press(h, '授权管理', group='')
    reply = str(await press(h, '拉黑列表', group=''))
    assert '已拉黑（宽范围）' in reply
    assert '后台「授权管理」' in reply
    assert all('解除' not in b['text'] for row in h.sender.keyboards[-1] for b in row)


@pytest.mark.parametrize('rule_group,show_guidance', [('group-a', True), ('', True), ('group-b', False)])
async def test_empty_denial_list_guides_owner_for_applicable_all_member_rule(menu, rule_group, show_guidance):
    h = menu
    await members(h, 0)
    await h.access.manage_access('bot-a', 'ninja3', 'deny', function='query', group=rule_group)
    before = await h.access.access_snapshot('bot-a', 'ninja3')

    await private_group(h)
    await press(h, '授权管理', group='')
    reply = await press(h, '拉黑列表', group='')
    expected = '拉黑列表（0 人，第 1 页）'
    if show_guidance:
        expected += '\n宽范围拉黑请在后台「授权管理」处理'
    assert reply == [expected]
    assert [[b['text'] for b in row] for row in h.sender.keyboards[-1]] == [['返回']]
    assert await h.access.access_snapshot('bot-a', 'ninja3') == before


async def test_unblock_preserves_broad_denial_and_explains_repeated_click(menu):
    h = menu
    await members(h, 2)
    await h.ninja().declare(h.access, 'bot-b')
    await h.access.manage_access('bot-a', 'ninja3', 'deny', function='query', group='group-a', member='member-1')
    await h.access.manage_access('bot-a', 'ninja3', 'deny', function='query', member='member-0')
    await h.access.manage_access('bot-a', 'ninja3', 'deny', function='query', member='member-1')
    await h.access.manage_access('bot-a', 'ninja3', 'deny', function='query', group='group-b', member='member-1')
    await h.access.manage_access('bot-b', 'ninja3', 'deny', function='query', group='group-a', member='member-1')
    before = await h.access.access_snapshot('bot-a', 'ninja3')
    other_bot = await h.access.access_snapshot('bot-b', 'ninja3')
    await private_group(h)
    await press(h, '授权管理', group='')
    reply = str(await press(h, '拉黑列表', group=''))
    assert '已拉黑（本群与宽范围）' in reply
    assert '后台「授权管理」' in reply
    unblock = button(h, '2. 解除本群拉黑')
    assert all(b['text'] != '1. 解除本群拉黑' for row in h.sender.keyboards[-1] for b in row)

    await h.click(unblock, user='owner-a', group='group-a')
    assert '不匹配' in str(h.texts())
    await h.click(unblock, user='owner-b', bot='bot-b')
    assert '不匹配' in str(h.texts())
    assert await h.access.access_snapshot('bot-a', 'ninja3') == before

    await h.click(unblock, user='owner-a')
    reply = str(h.texts())
    assert '已解除' in reply and '仍受宽范围拉黑限制' in reply and '后台「授权管理」' in reply
    remaining = await h.access.evaluate('bot-a', 'ninja3', 'query', 'group-a', 'member-1', action='invoke')
    assert remaining['reason'] == 'denied'
    assert [deny['group'] for deny in remaining['denies']] == ['']
    after = await h.access.access_snapshot('bot-a', 'ninja3')
    assert after['denies'] == [deny for deny in before['denies'] if deny['group'] != 'group-a']
    assert await h.access.access_snapshot('bot-b', 'ninja3') == other_bot

    assert await h.modules.reload('owner_menu')
    await h.click(unblock, user='owner-a')
    reply = str(h.texts())
    assert '已解除' not in reply and '仍受宽范围拉黑限制' in reply
    repeated = await h.access.evaluate('bot-a', 'ninja3', 'query', 'group-a', 'member-1', action='invoke')
    assert (repeated['version'], repeated['denies']) == (remaining['version'], remaining['denies'])


@pytest.mark.parametrize('change,message', [
    ('owner', '仅主人可用'),
    ('binding', '忍3功能未启用'),
    ('emergency', '紧急模式已开启'),
])
async def test_unblock_rechecks_permissions_when_handling_click(menu, monkeypatch, change, message):
    from core.base.config import cfg

    h = menu
    await members(h, 1)
    await h.access.manage_access('bot-a', 'ninja3', 'deny', function='query', group='group-a', member='member-0')
    await private_group(h)
    await press(h, '授权管理', group='')
    await press(h, '拉黑列表', group='')
    unblock = button(h, '1. 解除本群拉黑')
    before = await h.access.access_snapshot('bot-a', 'ninja3')

    if change == 'owner':
        monkeypatch.setitem(cfg.get_bot_config('bot-a'), 'owner_ids', [])
    elif change == 'binding':
        h.plugins.set_plugin_bots({'ninja3': ['bot-b']})
    else:
        monkeypatch.setattr(h.ninja().emergency, 'active', lambda bot: True)
    await h.click(unblock, user='owner-a')
    assert message in str(h.texts())
    assert await h.access.access_snapshot('bot-a', 'ninja3') == before


async def test_pagination_state_change_resets_first_page(menu):
    h = menu
    await members(h, 5)
    await private_group(h)
    await press(h, '授权管理', group='')
    await press(h, '成员列表', group='')
    data = button(h, '下一页')
    await h.state.confirm_member('bot-a', 'group-a', 'member-new', evidence='new')
    await h.click(data, user='owner-a')
    assert '第一页' in str(h.texts())


async def test_ninja_owner_button_opens_menu(menu):
    h = menu
    await h.setup()
    await h.say('菜单', user='owner-a')
    data = button(h, '主人菜单')
    await h.click(data, user='MEMBERA', group='group-a')
    assert h.texts() == ['仅主人可用']
    await h.click(data, user='owner-a', group='group-a')
    assert '主人菜单' in str(h.texts())


@pytest.mark.parametrize('count', [0, 2, 101])
async def test_recovery_known_members_only_and_no_grants(menu, count):
    h = menu
    await members(h, count)
    await private_group(h)
    before = await h.menu().known('bot-a', 'group-a')
    await press(h, '群状态', group='')
    reply = await press(h, '全部确认在群并恢复', group='')
    assert f'已确认 {len(before)} 人' in str(reply) and '个群已恢复' in str(reply)
    after = await h.menu().known('bot-a', 'group-a')
    assert {r['member'] for r in after} == {r['member'] for r in before}
    for record in after:
        assert record['source'] == 'owner_confirmed'
        assert record['member_role'] is None
        assert '主人在主人菜单批量确认' in record['evidence']
    snap = await h.state.snapshot('bot-a')
    assert not snap['complete'] and not snap['groups'][0]['roster']['complete']
    assert not (await h.access.access_snapshot('bot-a', 'ninja3'))['grants']


@pytest.mark.parametrize('failure', ['false', 'exception', 'partial_write', 'range_change'])
async def test_recovery_partial_failure_honest_result(menu, monkeypatch, failure):
    h = menu
    await members(h, 2)
    await private_group(h)
    await press(h, '群状态', group='')
    from unittest.mock import AsyncMock
    original = h.state.confirm_member
    calls = []
    async def confirm(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2 and failure == 'partial_write':
            raise OSError('fake disk failure')
        result = await original(*args, **kwargs)
        if len(calls) == 1 and failure == 'range_change':
            await original('bot-a', 'group-a', 'new-member', evidence='concurrent owner')
        return result
    monkeypatch.setattr(h.state, 'confirm_member', confirm)
    rebuild = AsyncMock(side_effect=RuntimeError('fake') if failure == 'exception' else None, return_value=False)
    monkeypatch.setattr(h.state, 'rebuild', rebuild)
    reply = await press(h, '全部确认在群并恢复', group='')
    assert '恢复未完成' in str(reply) and '个群已恢复' not in str(reply)
    if failure in {'partial_write', 'range_change'}:
        assert not rebuild.called


@pytest.mark.parametrize('outcome', ['sent', 'failed', 'unknown', 'no_address'])
async def test_startup_push_once_and_fallback(menu, monkeypatch, caplog, outcome):
    h = menu
    await members(h, 2)
    await h.say('普通消息', user='owner-a')
    if outcome != 'no_address':
        await h.event('忍3', user='owner-a')
        h.texts()
    sent = []
    async def send(address, content, **kwargs):
        sent.append((content, kwargs['buttons']))
        assert kwargs['send_check']()
        return {'sent': (True, {'id': 'fake'}), 'failed': (False, {'code': 400, 'message': 'sensitive body'}), 'unknown': (True, {})}[outcome]
    monkeypatch.setattr(h.sender, 'send_to_user', send)
    await h.modules.reload('group_state')
    await h.menu().push_pending('bot-a')
    await h.menu().push_pending('bot-a')
    assert len(sent) == (0 if outcome == 'no_address' else 1)
    assert 'sensitive body' not in caplog.text
    assert not await h.menu().store.all('bot-a', 'cards') if outcome in {'failed', 'no_address'} else True
    assert '待恢复' in str(await h.say('主人菜单', user='owner-a'))
    if outcome == 'sent':
        h.sender.keyboards.append(sent[0][1])
        assert '个群已恢复' in str(await press(h, '全部确认在群并恢复', group=''))


async def test_account_list_masked_and_updater_existing_entry(menu, monkeypatch):
    from unittest.mock import AsyncMock, Mock
    h = menu
    await members(h, 1)
    updater = Mock()
    updater.check_for_updates = AsyncMock(return_value={'has_update': False})
    updater.update_to_latest = AsyncMock(return_value={'success': False, 'message': 'CI 未通过'})
    updater.get_progress = Mock(return_value={'message': '未更新', 'progress': 0})
    monkeypatch.setattr(h.menu(), 'updater', lambda: updater)
    await private_group(h)
    await press(h, '忍3管理', group='')
    text = await press(h, '单账号改密', group='')
    assert 'fake-login' not in str(text) and 'fake-ninja-secret' not in str(text)
    assert '账号A' in str(text)
    await private_group(h)
    await press(h, '更新', group='')
    assert '最新版本' in str(await press(h, '检查更新', group=''))
    updater.check_for_updates.assert_awaited_once_with()
    await private_group(h)
    await press(h, '更新', group='')
    await press(h, '更新到最新', group='')
    await __import__('asyncio').gather(*list(h.menu().tasks))
    updater.update_to_latest.assert_awaited_once_with()


@pytest.mark.parametrize('seconds,accepted', [(299, True), (300, False)])
async def test_confirmation_ttl_exact_boundary(menu, seconds, accepted):
    h = menu
    await members(h, 1)
    await private_group(h)
    now = [1000.0]
    h.menu().clock = lambda: now[0]
    await press(h, '授权管理', group='')
    await press(h, '成员列表', group='')
    await press(h, '拉黑', group='')
    data = button(h, '确认')
    now[0] += seconds
    await h.click(data, user='owner-a')
    assert ('已拉黑' if accepted else '确认拉黑') in str(h.texts())
    if not accepted:
        assert not (await h.access.access_snapshot('bot-a', 'ninja3'))['denies']


@pytest.mark.parametrize('change', ['acl', 'member', 'owner', 'cancel', 'reject_buttons'])
async def test_confirmation_state_changes_and_cancel(menu, monkeypatch, change):
    from core.base.config import cfg
    h = menu
    await members(h, 1)
    await private_group(h)
    await press(h, '授权管理', group='')
    await press(h, '成员列表', group='')
    if change == 'reject_buttons':
        h.sender.reject_buttons = True
    reply = await press(h, '拉黑', group='')
    if change == 'reject_buttons':
        assert not h.menu().confirmations.pending
        assert '未执行' in str(reply)
        return
    data = button(h, '取消' if change == 'cancel' else '确认')
    if change == 'acl':
        await h.access.manage_access('bot-a', 'ninja3', 'deny', function='query', member='member-0')
    if change == 'member':
        await h.state.confirm_member('bot-a', 'group-a', 'member-0', evidence='changed')
    if change == 'owner':
        monkeypatch.setitem(cfg.get_bot_config('bot-a'), 'owner_ids', [])
    await h.click(data, user='owner-a')
    text = str(h.texts())
    assert '状态已变化' in text if change in {'acl', 'member'} else ('仅主人可用' in text if change == 'owner' else '已取消' in text)
    assert not [d for d in (await h.access.access_snapshot('bot-a', 'ninja3'))['denies'] if d['group'] == 'group-a']


async def test_private_delivery_send_check_blocks_changed_owner(menu, monkeypatch):
    from core.base.config import cfg
    h = menu
    await members(h, 1)
    await h.event('主人菜单', user='owner-a')
    h.texts()
    async def send(address, content, **kwargs):
        monkeypatch.setitem(cfg.get_bot_config('bot-a'), 'owner_ids', [])
        assert not kwargs['send_check']()
        return False, {'code': 'send_check_failed'}, {}
    monkeypatch.setattr(h.sender, 'send_to_user', send)
    await h.say('主人菜单', user='owner-a')
    await press(h, '授权管理')
    reply = await press(h, '成员列表')
    assert '未知成员' not in str(reply) and '共 ' in str(reply)


async def test_all_groups_recovery_and_bot_isolation(menu):
    h = menu
    await members(h, 1)
    await h.state.confirm_member('bot-a', 'group-b', 'member-b', evidence='fake')
    await h.state.confirm_member('bot-b', 'group-c', 'member-c', evidence='other bot')
    from socket_platform import until
    h.lifecycle('GROUP_MEMBER_REMOVE', member='member-b', group='group-b', sequence=2, timestamp=1000)
    await until(lambda: h.state.states['bot-a']['groups']['group-b']['members']['member-b']['status'] == 'left')
    await until(lambda: not h.state.notifications.busy('bot-a') and not h.state.pending_writes.get('bot-a'))
    await h.event('忍3', user='owner-a')
    h.texts()
    sent = []
    async def send(address, content, **kwargs):
        sent.append(kwargs['buttons'])
        return True, {'id': 'fake'}, {}
    h.sender.send_to_user = send
    await h.modules.reload('group_state')
    await h.menu().push_pending('bot-a')
    assert sent
    h.sender.keyboards.append(sent[0])
    assert '个群已恢复' in str(await press(h, '全部确认在群并恢复', group=''))
    assert (await h.state.fact('bot-a', 'group-b', 'member-b'))['member']['status'] == 'left'
    assert '主人在主人菜单批量确认' not in str((await h.state.fact('bot-b', 'group-c', 'member-c'))['member'].get('evidence'))


async def test_missing_dependencies_are_explicit(menu, monkeypatch):
    h = menu
    await h.say('主人菜单', user='owner-a')
    data = button(h, '授权管理')
    original = h.menu().module
    monkeypatch.setattr(h.menu(), 'module', lambda name: None if name == 'access_control' else original(name))
    await h.click(data, user='owner-a', group='group-a')
    h.texts()
    assert '授权模块未启用' in str(await press(h, '成员列表'))


@pytest.mark.parametrize('all_accounts', [False, True])
async def test_password_batch_buttons_real_engine_fake_platform(menu, changing, all_accounts):
    import asyncio
    h = menu
    await private_group(h)
    await press(h, '忍3管理', group='')
    await press(h, '批量改密', group='')
    await press(h, '全部' if all_accounts else '选择此账号', group='')
    batches = await h.ninja().password_batches.list('bot-a')
    assert batches and batches[-1]['state'] == 'selected' and h.center.changes == 0
    data = button(h, '确认')
    await h.click(data, user='owner-a')
    h.texts()
    await asyncio.gather(*list(h.ninja().password_batches.runners.values()))
    await h.finished()
    assert h.center.changes == 1
    await h.click(data, user='owner-a')
    assert '批量改密批次' in str(h.texts()) and h.center.changes == 1
    await private_group(h)
    await press(h, '忍3管理', group='')
    await press(h, '改密记录', group='')
    await press(h, '批量进度与取消', group='')
    assert '批量改密批次' in str(await press(h, '查看进度', group=''))
    assert '取消只停止未开始项' in str(await press(h, '取消未开始项', group=''))


async def test_simple_password_menu_confirms_one_account(menu, changing):
    h = menu
    await h.setup(name='另一个测试账号')
    await h.event('主人菜单', user='owner-a')
    await press(h, '忍3管理', group='')
    assert '批次' not in str(h.texts())
    await press(h, '单账号改密', group='')
    await press(h, '选择 1', group='')
    data = button(h, '确认')
    assert h.center.changes == 0
    await h.click(data, user='MEMBERA')
    assert h.center.changes == 0
    await h.click(data, user='owner-a')
    await h.finished()
    assert h.center.changes == 1


async def test_group_shortcut_changes_only_an_account_in_this_group(menu, changing):
    h = menu
    await h.setup(group='group-b', name='别群专属账号')
    await h.say('菜单', user='owner-a', group='group-a')
    listing = str(await press(h, '单账号改密'))
    assert '账号A' in listing and '别群专属账号' not in listing
    assert '账号A' in str(await press(h, '选择 1'))
    await press(h, '确认')
    await h.finished()
    assert h.center.changes == 1


async def test_private_group_settings_returns_through_the_group_picker(menu):
    h = menu
    await h.setup()
    await h.say('主人菜单', user='owner-a', group='group-a')
    await h.event('主人菜单', user='owner-a')
    await press(h, '忍3管理', group='')
    assert '请选择群' in str(await press(h, '群设置', group=''))
    settings = str(await press(h, '未知群（…up-a）', group=''))
    assert '本群查询：开放' in settings and '本群紧急模式 · 已关闭' in settings
    assert '确认关闭' in str(await press(h, '关闭本群', group=''))
    await press(h, '取消', group='')
    assert (await h.ninja().store.get('bot-a', 'groups', 'group-a'))['enabled']
    assert '请选择群' in str(await press(h, '返回', group=''))
    await press(h, '返回', group='')
    assert_ninja_home(h, active=False)


async def test_ninja_home_unreadable_emergency_shows_only_retry(menu, monkeypatch):
    h = menu
    emergency = h.ninja().emergency
    read_status = emergency.status

    async def unavailable(*args, **kwargs):
        raise OSError('simulated read failure')

    monkeypatch.setattr(emergency, 'status', unavailable)
    await h.event('主人菜单', user='owner-a')
    assert '暂不可读' in str(await press(h, '忍3管理', group=''))
    assert [[b['text'] for b in row] for row in h.sender.keyboards[-1]] == [['重试']]
    monkeypatch.setattr(emergency, 'status', read_status)
    await press(h, '重试', group='')
    assert_ninja_home(h, active=False)


async def test_private_sync_password_menu_binds_owner_and_returns_home(menu, changing):
    h = menu
    await h.event('主人菜单', user='owner-a')
    await press(h, '忍3管理', group='')
    await h.click(button(h, '同步密码'), user='MEMBERA')
    assert h.texts() == ['仅主人可用']
    prompt, = await press(h, '同步密码', group='')
    assert prompt == '请选择要同步密码的账号'
    await press(h, '账号A', group='')
    replies = await press(h, '取消', group='')
    assert replies[0] == '已取消' and replies[1].startswith('忍3管理')
    assert_ninja_home(h, active=False)
    assert await h.tasks.list('bot-a') == []
    assert not h.center.requests


async def test_emergency_menu_requires_confirmation_for_current_bot(menu, changing):
    from test_ninja3_emergency import wait_emergency

    h = menu
    second = await h.setup(name='另一个测试账号', login='16600000000')
    await h.setup(bot='bot-b', group='group-b', name='另一个 Bot 的账号')
    await h.event('主人菜单', user='owner-a')
    await press(h, '忍3管理', group='')
    assert_ninja_home(h, active=False)
    stale_enter = button(h, '开启全局紧急模式')
    message = await press(h, '开启全局紧急模式', group='')
    assert '当前机器人的全部 2 个忍3账号' in str(message)
    assert (await h.ninja_api('GET', 'emergency'))[1]['data']['state'] == 'inactive'
    assert h.center.changes == 0
    await press(h, '取消', group='')
    assert (await h.ninja_api('GET', 'emergency'))[1]['data']['state'] == 'inactive'
    await h.event('主人菜单', user='owner-a')
    await press(h, '忍3管理', group='')
    await press(h, '开启全局紧急模式', group='')
    data = button(h, '确认开启')
    await h.click(data, user='owner-b', bot='bot-b')
    assert h.center.changes == 0
    await h.click(data, user='owner-a')
    assert_ninja_home(h, active=True)
    await wait_emergency(h)
    result = (await h.ninja_api('GET', 'emergency'))[1]['data']
    assert {account['account'] for account in result['accounts']} == {h.account['id'], second['id']}
    assert (await h.ninja_api('GET', 'emergency', bot='bot-b'))[1]['data']['state'] == 'inactive'
    assert h.center.changes == 2
    await h.click(stale_enter, user='owner-a')
    assert '紧急模式状态已变化' in str(h.texts())
    assert_ninja_home(h, active=True)
    await h.click(data, user='owner-a')
    assert h.center.changes == 2


async def test_unsubmitted_password_selection_is_visible_in_private_results(menu, changing, monkeypatch):
    h = menu
    await h.event('主人菜单', user='owner-a')
    await press(h, '忍3管理', group='')
    await press(h, '单账号改密', group='')
    await press(h, '选择 1', group='')
    monkeypatch.setattr(h.tasks.cipher, '_fernet', None)
    await press(h, '确认', group='')
    await h.event('主人菜单', user='owner-a')
    await press(h, '忍3管理', group='')
    results = str(await press(h, '改密记录', group=''))
    assert '账号A' in results and '尚未提交' in results
    assert not h.center.requests


@pytest.mark.parametrize('change', ['add', 'delete', 'rebind', 'before_write'])
async def test_emergency_menu_requires_new_confirmation_when_accounts_change(menu, changing, monkeypatch, change):
    from test_ninja3_emergency import wait_emergency

    h = menu
    await h.event('主人菜单', user='owner-a')
    await press(h, '忍3管理', group='')
    await press(h, '开启全局紧急模式', group='')
    token = button(h, '确认开启')

    path = f'accounts/{h.account["id"]}'
    if change == 'add':
        await h.setup(name='新账号', login='fake-added-login')
    elif change == 'delete':
        assert (await h.ninja_api('DELETE', path))[0] == 200
    elif change == 'rebind':
        assert (await h.ninja_api('PATCH', path, {'login': 'fake-rebound-login'}))[0] == 200
    else:
        emergency = h.ninja().emergency
        enter = emergency.enter

        async def enter_after_account_added(bot, **kwargs):
            await h.setup(name='刚加的账号', login='fake-concurrent-login')
            return await enter(bot, **kwargs)

        monkeypatch.setattr(emergency, 'enter', enter_after_account_added)

    await h.click(token, user='owner-a')
    await wait_emergency(h)
    assert '已变化' in str(h.texts())
    assert (await h.ninja_api('GET', 'emergency'))[1]['data']['state'] == 'inactive'
    assert not h.center.requests


@pytest.mark.parametrize('replaced_emergency', [False, True])
async def test_emergency_results_and_confirmed_exit_stay_in_owner_private_chat(menu, changing, monkeypatch, replaced_emergency):
    from test_ninja3_emergency import confirm_global, wait_emergency

    h = menu
    await h.setup(name='另一个失败账号')
    monkeypatch.setattr(h.tasks.cipher, '_fernet', None)
    await confirm_global(h, '忍3紧急模式')
    await wait_emergency(h)

    await h.say('主人菜单', user='owner-a')
    await press(h, '忍3管理')
    group_result = str(await press(h, '改密记录'))
    assert '紧急模式已开启' in group_result
    await press(h, '逐个查看')
    assert '另一个失败账号' not in str(h.texts())

    await h.event('主人菜单', user='owner-a')
    await press(h, '忍3管理', group='')
    await press(h, '改密记录', group='')
    rows = str(await press(h, '逐个查看', group=''))
    assert '账号A' in rows and '另一个失败账号' in rows and '没有改' in rows
    await press(h, '返回', group='')
    await press(h, '退出全局紧急模式', group='')
    token = button(h, '确认退出')
    await h.click(token, user='MEMBERA')
    assert (await h.ninja_api('GET', 'emergency'))[1]['data']['state'] == 'active'
    await press(h, '取消', group='')
    assert (await h.ninja_api('GET', 'emergency'))[1]['data']['state'] == 'active'

    await h.event('主人菜单', user='owner-a')
    await press(h, '忍3管理', group='')
    await press(h, '改密记录', group='')
    await press(h, '退出全局紧急模式', group='')
    token = button(h, '确认退出')
    previous = (await h.ninja_api('GET', 'emergency'))[1]['data']
    if replaced_emergency:
        mode = h.ninja().emergency
        exit_emergency = mode.exit

        async def exit_after_peer_restarts(bot, **kwargs):
            await exit_emergency(bot)
            await mode.enter(bot)
            await wait_emergency(h)
            return await exit_emergency(bot, **kwargs)

        monkeypatch.setattr(mode, 'exit', exit_after_peer_restarts)
    await h.click(token, user='owner-a')
    messages = str(h.texts())
    current = (await h.ninja_api('GET', 'emergency'))[1]['data']
    if replaced_emergency:
        assert '紧急模式已变化' in messages
        assert current['state'] == 'active' and current['generation'] != previous['generation']
    else:
        assert '紧急模式已退出' in messages
        assert current['state'] == 'exited'
        assert_ninja_home(h, active=False)
    assert not h.center.requests


async def test_batch_all_accounts_changed_after_selection(menu, changing):
    h = menu
    await private_group(h)
    await press(h, '忍3管理', group='')
    await press(h, '批量改密', group='')
    await press(h, '全部', group='')
    data = button(h, '确认')
    await h.setup(name='new-account')
    await h.click(data, user='owner-a')
    assert '状态已变化' in str(h.texts()) and h.center.changes == 0


@pytest.mark.parametrize('path', [
    ['群状态', '刷新'], ['群状态', '恢复基线'], ['群状态', '全部确认在群并恢复'],
    ['授权管理', '成员列表'], ['授权管理', '授权列表'], ['授权管理', '拉黑列表'], ['授权管理', '未授权查询通知'],
    ['授权管理', '成员列表', '授权'], ['授权管理', '成员列表', '撤销'], ['授权管理', '成员列表', '拉黑'],
    ['忍3管理', '批量改密'], ['忍3管理', '改密记录', '批量进度与取消'],
    ['忍3管理', '群设置', '开放本群'], ['忍3管理', '群设置', '关闭本群'], ['忍3管理', '批量改密', '全部'],
    ['忍3管理', '单账号改密'], ['忍3管理', '开启全局紧急模式'], ['忍3管理', '改密记录'],
    ['更新', '检查更新'], ['更新', '更新到最新'], ['更新', '更新进度'],
])
async def test_every_action_rechecks_actor(menu, monkeypatch, path):
    from unittest.mock import Mock

    from core.base.config import cfg
    h = menu
    await members(h, 1)
    monkeypatch.setattr(h.menu(), 'updater', lambda: Mock())
    await private_group(h)
    for name in path[:-1]:
        await press(h, name, group='')
    data = button(h, path[-1])
    acl_before = await h.access.access_snapshot('bot-a', 'ninja3')
    groups_before = await h.ninja().manage_group('bot-a', 'list')
    await h.click(data, user='MEMBERA')
    assert h.texts() == ['仅主人可用']
    monkeypatch.setitem(cfg.get_bot_config('bot-a'), 'owner_ids', [])
    await h.click(data, user='owner-a')
    assert h.texts() == ['仅主人可用']
    assert await h.access.access_snapshot('bot-a', 'ninja3') == acl_before
    assert await h.ninja().manage_group('bot-a', 'list') == groups_before
    assert not await h.ninja().password_batches.list('bot-a')
    assert not await h.ninja().store.all('bot-a', 'notices')


async def test_private_confirmation_atomic_acl_boundary(menu, monkeypatch):
    h = menu
    await members(h, 1)
    await private_group(h)
    await press(h, '授权管理', group='')
    await press(h, '成员列表', group='')
    await press(h, '拉黑', group='')
    original = h.access.manage_access
    async def race(*args, **kwargs):
        if args[2] == 'deny':
            await original('bot-a', 'ninja3', 'deny', function='query', member='member-0')
        return await original(*args, **kwargs)
    monkeypatch.setattr(h.access, 'manage_access', race)
    assert '状态已变化' in str(await press(h, '确认', group=''))
    assert not [d for d in (await h.access.access_snapshot('bot-a', 'ninja3'))['denies'] if d['group'] == 'group-a']


async def test_deny_confirmation_rechecks_existing_emergency_gate(menu, monkeypatch):
    h = menu
    await members(h, 1)
    await private_group(h)
    await press(h, '授权管理', group='')
    await press(h, '成员列表', group='')
    await press(h, '拉黑', group='')
    monkeypatch.setattr(h.ninja().emergency, 'active', lambda bot: True)
    reply = await press(h, '确认', group='')
    assert '状态已变化' in str(reply)
    assert not (await h.access.access_snapshot('bot-a', 'ninja3'))['denies']


async def test_empty_new_consumer_lists_and_button_return(menu):
    h = menu
    await h.say('主人菜单', user='owner-a')
    await private_group(h)
    await press(h, '授权管理', group='')
    reply = await press(h, '成员列表', group='')
    assert '成员列表' in str(reply)
    await press(h, '返回', group='')
    await press(h, '返回', group='')
    await press(h, '忍3管理', group='')
    await press(h, '群设置', group='')
    await press(h, '开放本群', group='')
    await press(h, '返回', group='')
    assert '主人菜单' in str(await press(h, '返回', group=''))


@pytest.mark.parametrize('change', ['reload', 'disable', 'binding'])
async def test_pending_deny_dependency_revalidation(menu, monkeypatch, change):
    h = menu
    await members(h, 1)
    await private_group(h)
    await press(h, '授权管理', group='')
    await press(h, '成员列表', group='')
    await press(h, '拉黑', group='')
    data = button(h, '确认')
    if change == 'reload':
        await h.plugins.reload('ninja3')
    elif change == 'disable':
        await h.plugins.unload('ninja3')
    else:
        monkeypatch.setattr(h.ninja(), 'plugin_available', lambda bot: False)
    await h.click(data, user='owner-a')
    assert '已拉黑' not in str(h.texts())
    assert not (await h.access.access_snapshot('bot-a', 'ninja3'))['denies']


async def test_confirmation_cancel_has_clickable_return(menu):
    h = menu
    await members(h, 1)
    await private_group(h)
    await press(h, '授权管理', group='')
    await press(h, '成员列表', group='')
    await press(h, '拉黑', group='')
    assert '已取消' in str(await press(h, '取消', group=''))
    assert '主人菜单' in str(await press(h, '返回', group=''))


async def test_deny_state_becomes_unavailable_during_offer(menu, monkeypatch):
    h = menu
    await members(h, 1)
    await private_group(h)
    await press(h, '授权管理', group='')
    await press(h, '成员列表', group='')
    original = h.access.evaluate
    async def evaluate(*args, **kwargs):
        decision = await original(*args, **kwargs)
        monkeypatch.setattr(h.ninja().emergency, 'active', lambda bot: True)
        return decision
    monkeypatch.setattr(h.access, 'evaluate', evaluate)
    assert '状态已变化' in str(await press(h, '拉黑', group=''))
    assert not h.menu().confirmations.pending
    assert not (await h.access.access_snapshot('bot-a', 'ninja3'))['denies']


@pytest.mark.parametrize('verify_after_leave', [False, True])
async def test_bulk_recovery_keeps_departed_members_left(menu, verify_after_leave):
    from socket_platform import until

    h = menu
    await members(h, 2)
    await h.access.manage_access('bot-a', 'ninja3', 'policy', function='query', policy={'kind': 'group', 'groups': ['group-a']})
    assert (await h.access.evaluate('bot-a', 'ninja3', 'query', 'group-a', 'member-1'))['allowed']
    h.lifecycle('GROUP_MEMBER_REMOVE', member='member-1', sequence=2, timestamp=1000)
    await until(lambda: h.state.states['bot-a']['groups']['group-a']['members']['member-1']['status'] == 'left')
    await until(lambda: not h.state.notifications.busy('bot-a') and not h.state.pending_writes.get('bot-a'))
    await h.say('普通消息', user='member-new')
    before = (await h.state.fact('bot-a', 'group-a', 'member-1'))['member']
    if verify_after_leave:
        response = await h.api('POST', 'member', body={'group': 'group-a', 'member': 'member-1'})
        assert response.status == 200
    before = (await h.state.fact('bot-a', 'group-a', 'member-1'))['member']
    for _ in range(2):
        await private_group(h)
        await press(h, '群状态', group='')
        reply = await press(h, '全部确认在群并恢复', group='')
        after = (await h.state.fact('bot-a', 'group-a', 'member-1'))['member']
        assert after['status'] == 'left' and after['state'] != 'present'
        assert after['cycle'] == before['cycle'] and after['source'] == before['source']
        assert '跳过 1 名已退群成员' in str(reply)
        assert not (await h.access.evaluate('bot-a', 'ninja3', 'query', 'group-a', 'member-1'))['allowed']
        assert (await h.state.fact('bot-a', 'group-a', 'member-0'))['member']['source'] == 'owner_confirmed'
        assert (await h.state.fact('bot-a', 'group-a', 'member-new'))['member']['source'] == 'owner_confirmed'
    assert await h.modules.reload('group_state')
    after = (await h.state.fact('bot-a', 'group-a', 'member-1'))['member']
    assert after['status'] == 'left' and after['cycle'] == before['cycle']
    response = await h.api('POST', 'confirm-member', body={'group': 'group-a', 'member': 'member-1', 'evidence': '主人单人核对'})
    assert response.status == 200, await response.text()
    assert (await h.state.fact('bot-a', 'group-a', 'member-1'))['member']['status'] == 'present'


async def test_bulk_recovery_rechecks_leave_before_confirmation(menu, monkeypatch):
    from socket_platform import until

    h = menu
    await members(h, 1)
    await private_group(h)
    await press(h, '群状态', group='')
    original = h.state.confirm_member
    left = []

    async def leave_before_confirm(bot, group, member, **kwargs):
        if not left:
            left.append(member)
            h.lifecycle('GROUP_MEMBER_REMOVE', member=member, sequence=2, timestamp=1000)
            await until(lambda: h.state.states[bot]['groups'][group]['members'][member]['status'] == 'left')
            await until(lambda: not h.state.notifications.busy(bot) and not h.state.pending_writes.get(bot))
        return await original(bot, group, member, **kwargs)

    monkeypatch.setattr(h.state, 'confirm_member', leave_before_confirm)
    reply = await press(h, '全部确认在群并恢复', group='')
    member = (await h.state.fact('bot-a', 'group-a', left[0]))['member']
    assert member['status'] == 'left' and member['state'] == 'left'
    assert '恢复未完成' in str(reply)
    assert '已确认 0/' in str(reply)


async def test_rebuild_without_member_permission_guides_to_owner_confirmation(menu):
    # The fake platform answers member queries with 11253, like a Bot without member permission.
    h = menu
    await members(h, 2)
    await private_group(h)
    await press(h, '群状态', group='')
    reply = await press(h, '恢复基线', group='')
    assert '已确认 0 人' not in str(reply)
    assert '没有开放成员核验权限' in str(reply) and '需要主人确认' in str(reply)
    assert '全部确认在群并恢复' in str(h.sender.keyboards)
    for member in ('member-0', 'member-1'):
        assert not (await h.state.fact('bot-a', 'group-a', member))['member']['reliable']
    await h.click(next(b['data'] for kb in reversed(h.sender.keyboards) for row in kb for b in row if b['text'] == '全部确认在群并恢复'), user='owner-a', group='')
    assert '个群已恢复' in str(h.texts())
    for member in ('member-0', 'member-1'):
        assert (await h.state.fact('bot-a', 'group-a', member))['member']['source'] == 'owner_confirmed'


async def test_group_card_confirmation_covers_every_known_group(menu):
    # Rebuilding re-verifies every group; confirming only the clicked group cannot succeed.
    h = menu
    await h.setup()
    for group, member in (('group-a', 'member-a'), ('group-b', 'member-b')):
        await h.state.refresh('bot-a', group)
        await h.state.confirm_member('bot-a', group, member, evidence='fake verification')
    assert await h.state.rebuild('bot-a')
    await private_group(h)
    await press(h, '群状态', group='')
    reply = await press(h, '全部确认在群并恢复', group='')
    assert '个群已恢复' in str(reply), reply
    assert (await h.state.fact('bot-a', 'group-b', 'member-b'))['member']['source'] == 'owner_confirmed'


@pytest.mark.parametrize('stage', ['list', 'confirmation', 'submit'])
@pytest.mark.parametrize('change', ['close', 'remove'])
async def test_owner_group_password_scope_is_checked_before_write(menu, changing, monkeypatch, stage, change):
    from plugins.ninja3.password_protocol import ChangeResult, RemoteStatus, Stage

    h = menu
    await h.setup(group='group-b', name='乙群独有')
    path = f'accounts/{h.account["id"]}'
    assert (await h.ninja_api('PATCH', path, {'open_groups': ['group-a', 'group-b']}))[0] == 200
    writes = []

    async def change_scope():
        if change == 'close':
            assert (await h.ninja_api('POST', 'groups', {'group': 'group-a', 'enabled': False}))[0] == 200
        else:
            assert (await h.ninja_api('PATCH', path, {'open_groups': ['group-b']}))[0] == 200

    async def protocol(_values, *, before_submit):
        await change_scope()
        await before_submit()
        writes.append(True)
        return ChangeResult(RemoteStatus.REPORTED_SUCCESS, Stage.CHANGE)

    monkeypatch.setattr(h.tasks, 'protocol', protocol)
    await h.say('', user='owner-a')
    text = str(await press(h, '单账号改密'))
    assert '账号A' in text and '乙群独有' not in text
    if stage == 'list':
        await change_scope()
        assert '范围已变化' in str(await press(h, '选择 1'))
        assert not await h.tasks.list('bot-a')
        return
    assert '单账号改密' in str(await press(h, '选择 1'))
    confirm = button(h, '确认')
    if stage == 'confirmation':
        await change_scope()
    for _ in range(2):
        await h.click(confirm, user='owner-a', group='group-a')
        assert '乙群独有' not in str(h.texts())
    await h.finished()
    assert not writes and not h.center.requests
    task, = await h.tasks.list('bot-a')
    assert task['state'] == ('selected' if stage == 'confirmation' else 'released')


async def test_owner_group_return_keeps_entrance_and_confirmation_parent(menu, changing):
    h = menu
    await h.say('', user='owner-a')
    await press(h, '单账号改密')
    await press(h, '选择 1')
    assert '单账号改密 · 选账号' in str(await press(h, '取消'))
    assert '忍3 · 主人快捷菜单' in str(await press(h, '返回'))
    await h.say('忍3', user='owner-a')
    await press(h, '单账号改密')
    assert '忍3管理' in str(await press(h, '返回'))
    assert '忍3 · 主人快捷菜单' in str(await press(h, '返回'))
    assert not h.center.requests


@pytest.mark.parametrize('command', ['改密 账号A', '自动改密 账号A', '改密记录', '同步密码 账号A'])
async def test_group_cards_are_suppressed_if_scope_changes_while_sender_prepares(menu, changing, monkeypatch, command):
    h = menu
    if command.startswith('同步密码'):
        await h.state.confirm_member('bot-a', 'group-a', 'owner-a', evidence='synthetic verification')
        await h.state.refresh('bot-a', 'group-a')
    else:
        await h.select()
    send = h.sender.reply
    blocked = []

    async def delayed(event, content=None, **kwargs):
        if '账号A' in content:
            assert kwargs['send_check']()
            path = f'accounts/{h.account["id"]}'
            assert (await h.ninja_api('PATCH', path, {'open_groups': []}))[0] == 200
            assert not kwargs['send_check']()
            blocked.append(content)
            return False, {'code': 'send_check_failed'}, {}
        return await send(event, content, **kwargs)

    monkeypatch.setattr(h.sender, 'reply', delayed)
    assert '账号A' not in str(await h.say(command, user='owner-a'))
    assert len(blocked) == 1 and not h.center.requests


async def test_owner_home_reports_uncertain_emergency_entry(menu, changing, monkeypatch):
    import sqlite3

    h = menu
    emergency = h.ninja().emergency
    save = emergency._save

    def fail_initial_write(conn, scope, record):
        if record['phase'] == 'starting':
            raise sqlite3.OperationalError('synthetic write failure')
        return save(conn, scope, record)

    monkeypatch.setattr(emergency, '_save', fail_initial_write)
    await h.say('忍3', user='owner-a')
    await press(h, '开启全局紧急模式')
    reply = str(await press(h, '确认开启'))
    assert '状态暂不可读' in reply and '已关闭' not in reply
    assert [b['text'] for row in h.sender.keyboards[-1] for b in row] == ['重试']
    assert not await h.say('账号 账号A', user='MEMBERA')
    assert not h.center.requests


async def test_emergency_confirmation_snapshot_race_refreshes_once(menu, changing, monkeypatch):
    h = menu
    emergency = h.ninja().emergency
    review = emergency.review_entry
    calls = 0

    async def racing_review(*args, **kwargs):
        nonlocal calls
        calls += 1
        transition, accounts = await review(*args, **kwargs)
        if calls == 2:
            return ('synthetic-replacement', 'active', 'running'), accounts
        return transition, accounts

    monkeypatch.setattr(emergency, 'review_entry', racing_review)
    await h.say('忍3', user='owner-a')
    replies = await press(h, '开启全局紧急模式')
    assert len([reply for reply in replies if reply.startswith('忍3管理')]) == 1
    assert any('状态已变化' in reply for reply in replies)
    assert not h.menu().confirmations.pending and not h.center.requests


async def test_stale_group_emergency_button_refreshes_owner_shortcut(menu, changing):
    from test_ninja3_emergency import wait_emergency

    h = menu
    await h.say('', user='owner-a')
    stale = button(h, '开启本群紧急模式')
    await press(h, '开启本群紧急模式')
    await press(h, '确认开启')
    await wait_emergency(h)
    await h.click(stale, user='owner-a', group='group-a')
    replies = h.texts()
    assert any('本群紧急模式已变化' in reply for reply in replies)
    assert sum(reply.startswith('忍3 · 主人快捷菜单') for reply in replies) == 1
    assert button(h, '退出本群紧急模式')
    assert h.center.changes == 1


async def test_group_records_filter_to_current_group_before_limiting(menu, changing):
    h = menu
    await h.select()
    for index in range(4):
        target = await h.setup(group='group-b', name=f'乙群独有{index}')
        await h.select(target['id'])
    replies = str(await h.say('改密记录 账号A', user='owner-a'))
    assert '账号A' in replies and '尚未提交' in replies and '乙群独有' not in replies
    replies = str(await h.say('改密记录', user='owner-a'))
    assert '账号A' in replies and '乙群独有' not in replies
    assert not h.center.requests
