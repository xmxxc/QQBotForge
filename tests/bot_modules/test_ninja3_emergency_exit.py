"""Emergency exit buttons through QQ callbacks and a locally paused runner."""

import asyncio

import pytest
from account_host import account_host as account_host  # noqa: F401
from test_access_control import access_host as access_host  # noqa: F401
from test_ninja3 import ninja as ninja  # noqa: F401
from test_ninja3_emergency import wait_emergency
from test_ninja3_group_admin import BOT, FIRST, GROUP, OWNER, click, role
from test_ninja3_group_admin import configured as configured  # noqa: F401
from test_ninja3_password_tasks import forbid_game_network as forbid_game_network  # noqa: F401
from test_owner_menu import button, press
from test_owner_menu import menu as menu  # noqa: F401


@pytest.mark.parametrize(('actor', 'group'), [(FIRST, GROUP), (OWNER, GROUP), (OWNER, None)])
async def test_exit_card_from_startup_offers_confirmation_once_after_completion(configured, menu, monkeypatch, actor, group):
    h = configured
    mode = h.ninja().emergency
    release = asyncio.Event()
    claim = mode._claim_runner

    async def delayed_claim(*args):
        await release.wait()
        return await claim(*args)

    monkeypatch.setattr(mode, '_claim_runner', delayed_claim)
    if actor == FIRST:
        await role(h)
    scope = '本群' if group else '全局'
    await h.say('' if group else '忍3', user=actor)
    await press(h, f'开启{scope}紧急模式', user=actor)
    try:
        await press(h, '确认开启', user=actor)
        assert (await mode.status(BOT, group=group))['phase'] == 'starting'
        exit_button = button(h, f'退出{scope}紧急模式')
    finally:
        release.set()
        await wait_emergency(h)
    assert (await mode.status(BOT, group=group))['phase'] == 'complete'
    h.texts()
    replies = await click(h, exit_button, user=actor)
    assert len(replies) == 1 and '已变化' not in replies[0]
    assert not mode.current(BOT, group)
    await press(h, '确认退出', user=actor)
    assert mode.current(BOT, group)


@pytest.mark.parametrize('change', ['new_round', 'other_group', 'revoked', 'expired'])
async def test_exit_button_and_confirmation_remain_bound_to_round_and_authority(configured, monkeypatch, change):
    h = configured
    plugin = h.ninja()
    await role(h)
    await h.say('管理员菜单', user=FIRST)
    await press(h, '开启本群紧急模式', user=FIRST)
    await press(h, '确认开启', user=FIRST)
    await wait_emergency(h)
    exit_button = button(h, '退出本群紧急模式')
    await click(h, exit_button, user=FIRST)
    confirm = button(h, '确认退出')
    if change == 'new_round':
        await h.say('忍3退出本群紧急模式', user=OWNER)
        await press(h, '确认退出')
        assert plugin.emergency.current(BOT, GROUP)
        await h.say('忍3本群紧急模式', user=OWNER)
        await press(h, '确认开启')
        await wait_emergency(h)
    elif change == 'revoked':
        await role(h, grant=False)
    elif change == 'expired':
        later = plugin.clock() + 301
        monkeypatch.setattr(plugin, 'clock', lambda: later)

    group = 'group-b' if change == 'other_group' else GROUP
    start = len(h.sender.keyboards)
    await click(h, exit_button, user=FIRST, group=group)
    assert all(b['text'] != '确认退出' for card in h.sender.keyboards[start:] for row in card for b in row)
    await click(h, confirm, user=FIRST, group=group)
    assert not plugin.emergency.current(BOT, GROUP)
