"""Owner single-account confirmations through QQ cards and temporary SQLite."""
import asyncio
import sqlite3

import pytest
from account_host import account_host as account_host  # noqa: F401
from test_access_control import access_host as access_host  # noqa: F401
from test_ninja3 import ninja as ninja  # noqa: F401
from test_ninja3_password_tasks import CHANGE
from test_ninja3_password_tasks import changing as changing  # noqa: F401
from test_ninja3_password_tasks import forbid_game_network as forbid_game_network  # noqa: F401
from test_owner_menu import button, press
from test_owner_menu import menu as menu  # noqa: F401

from core.base.config import cfg

BOT = 'bot-a'


async def offer(h, group='group-a', *, detail=False):
    if group:
        await h.say('主人菜单', user='owner-a')
    else:
        await h.event('主人菜单', user='owner-a')
    await press(h, '忍3管理', group=group)
    if detail:
        await press(h, '账号详情', group=group)
        await press(h, '账号A', group=group)
        return str(await press(h, '单账号改密', group=group))
    await press(h, '单账号改密', group=group)
    return str(await press(h, '选择 1', group=group))


@pytest.mark.parametrize('group', ['group-a', ''])
@pytest.mark.parametrize('detail', [True, False])
async def test_owner_impact_tracks_scope_without_disclosing_groups(menu, changing, detail, group):
    h = menu
    await h.setup(group='group-b', name='另群账号')
    assert '其他开放群' not in await offer(h, group, detail=detail)
    await press(h, '取消', group=group)
    path = f'accounts/{h.account["id"]}'
    assert (await h.ninja_api('PATCH', path, {'open_groups': ['group-a', 'group-b']}))[0] == 200
    prompt = await offer(h, group, detail=detail)
    assert '其他开放群' in prompt and '旧密码会失效' in prompt
    assert 'group-b' not in prompt and '另群账号' not in prompt
    confirm = button(h, '确认')
    assert (await h.ninja_api('PATCH', path, {'open_groups': ['group-a']}))[0] == 200
    for _ in range(2):
        await h.click(confirm, user='owner-a', group=group)
    await h.finished()
    assert not h.center.requests


@pytest.mark.parametrize('group', ['group-a', ''])
async def test_owner_cancel_commit_before_ack_and_reopen(menu, changing, monkeypatch, group):
    h = menu
    await offer(h, group)
    confirm, cancel = button(h, '确认'), button(h, '取消')
    job, = await h.tasks.list(BOT)
    monkeypatch.setitem(cfg.get_bot_config(BOT), 'owner_ids', ['owner-a', 'owner-b'])
    for user, chat in [('owner-b', group), ('owner-a', 'group-b')]:
        await h.click(cancel, user=user, group=chat)
        assert '已取消' not in str(h.texts())
    assert (await h.tasks.get(BOT, job['id']))['state'] == 'selected'
    reply = h.menu().reply

    async def checked(event, text, **kwargs):
        if text == '已取消':
            saved = await h.tasks.get(BOT, job['id'])
            assert saved['state'] == 'cancelled' and saved['cancel_requested']
        return await reply(event, text, **kwargs)

    monkeypatch.setattr(h.menu(), 'reply', checked)
    assert '已取消' in str(await press(h, '取消', group=group))
    await press(h, '返回', group=group)
    assert '已取消' in str(await press(h, '改密记录', group=group))
    await offer(h, group)
    for card in (cancel, confirm):
        await h.click(card, user='owner-a', group=group)
        reply_text = str(h.texts())
        if not group and card == confirm:
            # Historical private navigation may offer a new card, never submit it.
            assert '随机密码' in reply_text and button(h, '确认') != confirm
        else:
            assert '失效' in reply_text
    old, new = await h.tasks.list(BOT)
    assert old['state'] == 'cancelled' and new['state'] == 'selected'
    await h.plugins.reload('ninja3')
    assert (await h.ninja().password_tasks.get(BOT, job['id']))['state'] == 'cancelled'
    assert not h.center.requests


async def test_owner_cancel_write_failure_rolls_back(menu, changing, monkeypatch):
    h = menu
    await offer(h)
    save = h.tasks._save

    def fail(*args):
        save(*args)
        raise sqlite3.OperationalError

    monkeypatch.setattr(h.tasks, '_save', fail)
    reply = str(await press(h, '取消'))
    assert '取消未完成' in reply and '已取消' not in reply
    job, = await h.tasks.list(BOT)
    assert job['state'] == 'selected' and not job['cancel_requested'] and not h.center.requests


async def test_owner_cancel_does_not_stop_another_confirmation(menu, changing):
    h = menu
    await offer(h)
    cancel = button(h, '取消')
    await offer(h)
    h.center.block_path = CHANGE
    await press(h, '确认')
    try:
        await asyncio.wait_for(h.center.entered.wait(), 5)
        await h.click(cancel, user='owner-a', group='group-a')
        assert '已取消' not in str(h.texts())
    finally:
        h.center.release.set()
        await h.finished()
    job, = await h.tasks.list(BOT)
    assert job['state'] == 'completed' and not job['cancel_requested'] and h.center.changes == 1
