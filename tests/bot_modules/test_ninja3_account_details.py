"""QQ account detail navigation and actions against temporary Ninja3 data."""

import asyncio

import httpx
from account_host import account_host as account_host  # noqa: F401
from test_access_control import access_host as access_host  # noqa: F401
from test_ninja3 import SECRET
from test_ninja3_password_tasks import OLD
from test_ninja3_password_tasks import changing as changing  # noqa: F401
from test_ninja3_password_tasks import forbid_game_network as forbid_game_network  # noqa: F401
from test_owner_menu import button, press
from test_owner_menu import menu as menu  # noqa: F401
from test_owner_menu import ninja as ninja  # noqa: F401

from plugins.ninja3.password_protocol import ErrorCode, VerifyResult


async def test_menu_and_command_scope_pagination_and_return(menu):
    h = menu
    for index in range(5):
        await h.setup(name=f'别名{index}')
    await h.setup(group='group-b', name='其他群账号')
    await h.say('主人菜单', user='owner-a')
    await press(h, '忍3管理')
    await press(h, '账号详情')
    await press(h, '下一页')
    title, = await press(h, '别名4')
    assert '暂无' in title and '本群查询' in title
    assert SECRET not in title and 'fake-login' not in title and '其他群账号' not in title
    assert '下一个' not in [b['text'] for row in h.sender.keyboards[-1] for b in row]
    assert title == (await h.say('账号详情 别名4', user='owner-a'))[0]
    assert '别名3' in (await press(h, '上一个'))[0]
    assert '第 2 页' in (await press(h, '返回'))[0]
    assert '找不到' in (await h.say('账号详情 其他群账号', user='owner-a'))[0]
    await h.event('账号详情 其他群账号', user='owner-a')
    assert '其他群账号' in str(h.texts())
    assert await h.say('账号详情 别名4', user='MEMBERA') == ['仅主人可在群聊或私聊查看账号详情']


async def test_old_selection_cannot_follow_rebound_removed_or_disabled_account(ninja):
    h = ninja
    first = await h.setup()
    await h.setup(name='补位账号')
    await h.say('账号详情', user='owner-a')
    old_button = button(h, '账号A')
    await h.click(old_button, user='owner-a', group='group-b')
    assert h.texts() == ['卡片已失效，请重新打开账号详情']
    await h.click(old_button, user='MEMBERA', group='group-a')
    assert h.texts() == []
    path = f'accounts/{first["id"]}'
    for change in ({'login': 'fake-rebound-login'}, {'enabled': False}, {'open_groups': []}):
        await h.say('账号详情', user='owner-a')
        old_button = button(h, '账号A')
        assert (await h.ninja_api('PATCH', path, change))[0] == 200
        await h.click(old_button, user='owner-a', group='group-a')
        reply, = h.texts()
        assert '目标状态已变化' in reply and '最近改密' not in reply
    assert '找不到' in (await h.say('账号详情 账号A', user='owner-a'))[0]


async def test_single_account_rotation_records_and_sync_handoff(ninja):
    h = ninja
    account = await h.setup()
    await h.state.confirm_member('bot-a', 'group-a', 'owner-a', evidence='synthetic owner verification')
    await h.state.refresh('bot-a', 'group-a')
    await h.say('账号详情 账号A', user='owner-a')
    labels = [[b['text'] for b in row] for row in h.sender.keyboards[-1]]
    assert labels == [['单账号改密', '同步密码'], ['自动改密', '改密记录'], ['返回']]
    assert '暂无' in (await press(h, '改密记录'))[0]
    await press(h, '返回')
    assert '10 分钟' in (await press(h, '自动改密'))[0]
    await press(h, '开启查密后延时改密')
    assert (await h.ninja().rotation.settings('bot-a', account['id']))['after_query_enabled']
    await press(h, '返回')
    assert '同步口令' in (await press(h, '同步密码'))[0]
    assert '最近改密' in (await press(h, '取消'))[-1]


async def test_password_confirm_is_scoped_to_original_account(changing):
    h = changing
    await h.setup(group='group-b', name='另一账号')
    path = f'accounts/{h.account["id"]}'
    await h.ninja_api('PATCH', path, {'open_groups': ['group-a', 'group-b']})
    await h.say('账号详情 账号A', user='owner-a')
    assert '其他开放群' in (await press(h, '单账号改密'))[0]
    confirm = button(h, '确认')
    await h.ninja_api('PATCH', path, {'open_groups': ['group-b']})
    await h.click(confirm, user='owner-a', group='group-a')
    assert '目标状态已变化' in str(h.texts())
    assert not h.center.requests
    await h.ninja_api('PATCH', path, {'open_groups': ['group-a', 'group-b']})
    await h.say('账号详情 账号A', user='owner-a')
    await press(h, '单账号改密')
    stale_confirm = button(h, '确认')
    await h.say('账号详情 账号A', user='owner-a')
    await press(h, '单账号改密')
    await press(h, '取消')
    assert not h.center.requests
    await press(h, '单账号改密')
    await press(h, '确认')
    await h.finished()
    h.texts()  # Consume the independent completion notification.
    assert h.center.changes == 1
    reply = await h.say('账号详情 账号A', user='owner-a')
    assert '已改密' in str(reply) and OLD not in str(reply)
    assert '已改密' in (await press(h, '改密记录'))[0]
    assert (await h.ninja().store.get('bot-a', 'accounts', h.account['id']))['password'] != OLD
    await h.click(stale_confirm, user='owner-a', group='group-a')
    assert '目标状态已变化' in str(h.texts())
    await h.finished()
    assert h.center.changes == 1


async def test_scope_changes_while_preparing_stop_remote_submit(changing):
    h = changing
    h.center.block_path = '/env.js'
    await h.say('账号详情 账号A', user='owner-a')
    await press(h, '单账号改密')
    await press(h, '确认')
    try:
        await asyncio.wait_for(h.center.entered.wait(), 3)
        detail = await h.say('账号详情 账号A', user='owner-a')
        assert '处理中' in str(detail)
        assert [b['text'] for row in h.sender.keyboards[-1] for b in row] == ['刷新状态', '改密记录', '返回']
        assert (await h.ninja_api('PATCH', f'accounts/{h.account["id"]}', {'enabled': False}))[0] == 200
    finally:
        h.center.release.set()
    await asyncio.gather(*list(h.tasks.workers.values()))
    assert h.center.changes == 0


async def test_unknown_result_shows_verification_guidance_within_existing_limits(changing):
    h = changing

    async def inconclusive(_values):
        return VerifyResult(False, ErrorCode.TIMEOUT)

    h.tasks.verifier = inconclusive
    h.center.change_result = httpx.ReadTimeout('fake-uncertain')
    task = await h.select()
    await h.action(task)
    await h.finished()
    h.texts()
    group, = await h.say('账号详情 账号A', user='owner-a')
    assert '结果待核验' in group and '主人私聊或后台' in group
    assert task['id'] not in group and OLD not in group
    await h.event('账号详情 账号A', user='owner-a')
    assert f'忍3核验 {task["id"]}' in str(h.texts())
    await h.action(task, 'verify')
    await h.finished()
    h.texts()
    group, = await h.say('账号详情 账号A', user='owner-a')
    assert '核验次数已达上限' in group
    assert h.center.changes == 1


async def test_emergency_invalidates_open_confirmation(changing, monkeypatch):
    h = changing
    await h.say('账号详情 账号A', user='owner-a')
    await press(h, '单账号改密')
    confirm = button(h, '确认')
    # Activate the emergency gate without running the separate emergency batch.
    emergency = h.ninja().emergency
    monkeypatch.setattr(emergency, '_start', lambda *_args: True)
    await emergency.enter('bot-a')
    h.texts()
    await h.click(confirm, user='owner-a', group='group-a')
    assert '目标状态已变化' in str(h.texts())
    assert not h.center.requests
    detail, = await h.say('账号详情 账号A', user='owner-a')
    assert '紧急模式暂停' in detail
    assert {'单账号改密', '同步密码'}.isdisjoint(b['text'] for row in h.sender.keyboards[-1] for b in row)


async def test_rebind_at_task_write_refreshes_original_account_list_page(changing, monkeypatch):
    h = changing
    for index in range(6):
        await h.setup(name=f'写入竞态{index}')
    await h.say('账号详情', user='owner-a')
    await press(h, '下一页')
    await press(h, '写入竞态4')
    await press(h, '单账号改密')
    account = next(account for account in (await h.ninja_api())[1]['data'] if account['name'] == '写入竞态4')
    original_select = h.tasks.select

    async def rebind_before_select(*args, **kwargs):
        status, _ = await h.ninja_api('PATCH', f'accounts/{account["id"]}', {'login': 'synthetic-rebind'})
        assert status == 200
        return await original_select(*args, **kwargs)

    monkeypatch.setattr(h.tasks, 'select', rebind_before_select)
    replies = await press(h, '确认')
    assert '目标状态已变化' in str(replies)
    assert sum('账号详情 · 第 2 页' in reply for reply in replies) == 1
    assert not await h.tasks.list('bot-a')
    assert not h.center.requests
