"""Automatic rotation through the authenticated settings and real Ninja3 query."""

import asyncio
from datetime import UTC, datetime

import pytest
from account_host import account_host as account_host  # noqa: F401
from test_access_control import access_host as access_host  # noqa: F401
from test_ninja3 import ninja as ninja  # noqa: F401
from test_ninja3_password_tasks import OLD
from test_ninja3_password_tasks import changing as changing  # noqa: F401
from test_ninja3_password_tasks import forbid_game_network as forbid_game_network  # noqa: F401


def timestamp(hour, minute=0):
    return datetime(2026, 12, 1, hour, minute, tzinfo=UTC).timestamp()


@pytest.fixture
async def rotation(changing):
    host = changing
    now = [timestamp(3, 50)]
    host.ninja().clock = lambda: now[0]
    host.ninja().rotation.started_at = now[0]

    async def tick(when):
        now[0] = when
        await host.ninja().rotation.tick()
        await host.finished()

    async def settings(method='GET', values=None, **kwargs):
        return await host.ninja_api(method, f'accounts/{host.account["id"]}/rotation', values, **kwargs)

    host.tick, host.settings, host.now = tick, settings, now
    return host


async def test_cron_uses_account_timezone_and_deduplicates_the_minute(rotation):
    host = rotation
    assert (await host.settings(authenticated=False))[0] == 401
    status, reply = await host.settings()
    assert status == 200 and not reply['data']['cron_enabled'] and not reply['data']['after_query_enabled']
    assert (await host.settings('PATCH', {'cron_enabled': True, 'cron': '0 12 * * *', 'timezone': 'Asia/Shanghai'}))[0] == 200
    await host.tick(timestamp(4) - 1)
    assert host.center.changes == 0
    host.now[0] = timestamp(4)
    await asyncio.gather(host.ninja().rotation.tick(), host.ninja().rotation.tick())
    await host.finished()
    await host.tick(timestamp(4) + 5)
    assert host.center.changes == 1
    assert [task['trigger'] for task in await host.tasks.list('bot-a')] == ['cron']


async def test_cron_fall_back_minute_occurs_twice_at_distinct_instants(rotation):
    host = rotation
    def fall_back(hour, minute):
        return datetime(2026, 11, 1, hour, minute, tzinfo=UTC).timestamp()

    host.now[0] = host.ninja().rotation.started_at = fall_back(8, 0)
    assert (await host.settings('PATCH', {'cron_enabled': True, 'cron': '30 1 * * *', 'timezone': 'America/Los_Angeles'}))[0] == 200
    await host.tick(fall_back(8, 30))
    await host.tick(fall_back(9, 30))
    assert host.center.changes == 2


async def test_latest_confirmed_password_delivery_delays_cron_and_rotates_once(rotation):
    host = rotation
    assert (await host.settings('PATCH', {'cron_enabled': True, 'cron': '0 4 * * *', 'timezone': 'UTC',
                                         'after_query_enabled': True, 'delay_minutes': 10}))[0] == 200
    await host.tick(timestamp(3, 51))
    assert (await host.say('账号 账号A', user='MEMBERA'))[-1] == OLD
    await host.tick(timestamp(4))
    assert host.center.changes == 0
    assert (await host.say('账号 账号A', user='MEMBERA'))[-1] == OLD
    await host.tick(timestamp(4, 9))
    assert host.center.changes == 0
    await host.tick(timestamp(4, 10))
    await host.tick(timestamp(4, 11))
    assert host.center.changes == 1
    assert [task['trigger'] for task in await host.tasks.list('bot-a')] == ['after_query']


@pytest.mark.parametrize('invalid', [
    {'cron_enabled': True}, {'cron': '@daily'}, {'cron': '0 0 * * * *'}, {'cron': '60 0 * * *'},
    {'timezone': 'Moon/Base'}, {'delay_minutes': 0}, {'delay_minutes': True}, {'after_query_enabled': 'true'},
])
async def test_invalid_settings_preserve_previous_configuration(rotation, invalid):
    host = rotation
    await host.settings('PATCH', {'after_query_enabled': True, 'delay_minutes': 20})
    original = await host.settings()
    assert (await host.settings('PATCH', invalid))[0] == 422
    assert await host.settings() == original
    assert (await host.settings(bot='bot-b'))[0] == 404


@pytest.mark.parametrize('result', [{}, {'code': 11253}])
async def test_only_confirmed_password_messages_start_timer(rotation, monkeypatch, result):
    host = rotation
    await host.settings('PATCH', {'after_query_enabled': True, 'delay_minutes': 1})
    assert await host.say('账号列表', user='MEMBERA')
    assert await host.say('账号 账号A', user='UNGRANTED')
    reply = host.sender.reply

    async def drop_password(event, content=None, **kwargs):
        if content == OLD:
            return result
        return await reply(event, content, **kwargs)

    monkeypatch.setattr(host.sender, 'reply', drop_password)
    assert OLD not in await host.say('账号 账号A', user='MEMBERA')
    assert (await host.settings())[1]['data']['pending_at'] is None
    await host.tick(timestamp(4))
    assert not host.center.requests


@pytest.mark.parametrize('changed', ['disable', 'credential', 'delete'])
async def test_old_window_cannot_rotate_a_different_or_disabled_account(rotation, changed):
    host = rotation
    await host.settings('PATCH', {'after_query_enabled': True, 'delay_minutes': 1})
    assert OLD in await host.say('账号 账号A', user='MEMBERA')
    assert (await host.settings())[1]['data']['pending_at'] == timestamp(3, 51)
    if changed == 'disable':
        assert (await host.settings('PATCH', {'after_query_enabled': False}))[0] == 200
    elif changed == 'credential':
        assert (await host.ninja_api('PATCH', f'accounts/{host.account["id"]}', {'password': 'fake-manual-change'}))[0] == 200
        assert (await host.ninja_api('PATCH', f'accounts/{host.account["id"]}', {'password': OLD}))[0] == 200
    else:
        assert (await host.ninja_api('DELETE', f'accounts/{host.account["id"]}'))[0] == 200
    await host.tick(timestamp(4))
    assert not host.center.requests


async def test_disabled_bot_never_rotates_a_scheduled_account(rotation, monkeypatch):
    from core.base.config import cfg

    host = rotation
    await host.settings('PATCH', {'cron_enabled': True, 'cron': '0 4 * * *', 'timezone': 'UTC'})
    monkeypatch.setitem(cfg.get_bot_config('bot-a'), 'enabled', False)
    await host.tick(timestamp(4))
    assert not host.center.requests


async def test_cron_does_not_catch_up_but_a_query_window_survives_reload(rotation, monkeypatch):
    host = rotation
    await host.settings('PATCH', {'cron_enabled': True, 'cron': '0 4 * * *', 'timezone': 'UTC',
                                  'after_query_enabled': True, 'delay_minutes': 10})
    assert OLD in await host.say('账号 账号A', user='MEMBERA')
    await host.tick(timestamp(3, 59))
    monkeypatch.setenv('NINJA3_INTENT_KEY_FILE', str(host.key_file))
    protocol = host.tasks.protocol
    assert await host.plugins.reload('ninja3')
    host.tasks = host.ninja().password_tasks
    host.tasks.protocol = protocol
    host.ninja().clock = lambda: host.now[0]
    host.ninja().rotation.started_at = timestamp(4, 1)
    assert (await host.settings())[1]['data']['pending_at'] == timestamp(4)
    await host.tick(timestamp(4, 1))
    assert host.center.changes == 1
    assert [task['trigger'] for task in await host.tasks.list('bot-a')] == ['after_query']


async def test_cron_waits_for_a_password_send_that_is_still_in_flight(rotation, monkeypatch):
    host = rotation
    await host.settings('PATCH', {'cron_enabled': True, 'cron': '0 4 * * *', 'timezone': 'UTC',
                                  'after_query_enabled': True, 'delay_minutes': 1})
    entered, release = asyncio.Event(), asyncio.Event()
    reply = host.sender.reply

    async def wait_on_password(event, content=None, **kwargs):
        if content == OLD:
            entered.set()
            await release.wait()
        return await reply(event, content, **kwargs)

    monkeypatch.setattr(host.sender, 'reply', wait_on_password)
    host.now[0] = timestamp(3, 59)
    query = asyncio.create_task(host.say('账号 账号A', user='MEMBERA'))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await host.tick(timestamp(4))
        assert not host.center.requests
    finally:
        release.set()
        assert OLD in await query
    await host.tick(timestamp(4) + 5)
    assert not host.center.requests
    await host.tick(timestamp(4, 1))
    assert host.center.changes == 1


async def test_reload_keeps_a_late_successful_send_and_its_full_window(rotation, monkeypatch):
    host = rotation
    await host.settings('PATCH', {'cron_enabled': True, 'cron': '0 4 * * *', 'timezone': 'UTC',
                                  'after_query_enabled': True, 'delay_minutes': 10})
    entered, release = asyncio.Event(), asyncio.Event()
    reply = host.sender.reply

    async def wait_on_password(event, content=None, **kwargs):
        if content == OLD:
            entered.set()
            await release.wait()
        return await reply(event, content, **kwargs)

    monkeypatch.setattr(host.sender, 'reply', wait_on_password)
    monkeypatch.setenv('NINJA3_INTENT_KEY_FILE', str(host.key_file))
    host.now[0] = timestamp(3, 59)
    query = asyncio.create_task(host.say('账号 账号A', user='MEMBERA'))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        protocol = host.tasks.protocol
        assert await host.plugins.reload('ninja3')
        host.tasks = host.ninja().password_tasks
        host.tasks.protocol = protocol
        host.ninja().clock = lambda: host.now[0]
        host.ninja().rotation.started_at = timestamp(3, 59)
        await host.tick(timestamp(4))
        assert not host.center.requests
    finally:
        release.set()
        assert OLD in await query
    assert (await host.settings())[1]['data']['pending_at'] == timestamp(4, 10)
    await host.tick(timestamp(4, 9))
    assert not host.center.requests
    await host.tick(timestamp(4, 10))
    assert host.center.changes == 1


async def test_processing_a_live_cron_slot_survives_an_unknown_send_past_that_minute(rotation, monkeypatch):
    host = rotation
    await host.settings('PATCH', {'cron_enabled': True, 'cron': '0 4 * * *', 'timezone': 'UTC'})
    entered, release = asyncio.Event(), asyncio.Event()
    reply = host.sender.reply

    async def wait_on_password(event, content=None, **kwargs):
        if content == OLD:
            entered.set()
            await release.wait()
            return {}
        return await reply(event, content, **kwargs)

    monkeypatch.setattr(host.sender, 'reply', wait_on_password)
    host.now[0] = timestamp(3, 59)
    query = asyncio.create_task(host.say('账号 账号A', user='MEMBERA'))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await host.tick(timestamp(4))
        await host.tick(timestamp(4, 1))
        assert not host.center.requests
    finally:
        release.set()
        assert OLD not in await query
    assert (await host.settings())[1]['data']['pending_at'] is None
    await host.tick(timestamp(4, 1) + 5)
    assert host.center.changes == 1
    assert [task['trigger'] for task in await host.tasks.list('bot-a')] == ['cron']


async def test_reenabling_after_query_cannot_revive_an_old_send(rotation, monkeypatch):
    host = rotation
    await host.settings('PATCH', {'after_query_enabled': True, 'delay_minutes': 1})
    reply = host.sender.reply

    async def change_policy(event, content=None, **kwargs):
        if content == OLD:
            assert (await host.settings('PATCH', {'after_query_enabled': False}))[0] == 200
            assert (await host.settings('PATCH', {'after_query_enabled': True}))[0] == 200
        return await reply(event, content, **kwargs)

    monkeypatch.setattr(host.sender, 'reply', change_policy)
    assert OLD in await host.say('账号 账号A', user='MEMBERA')
    assert (await host.settings())[1]['data']['pending_at'] is None
    await host.tick(timestamp(4))
    assert not host.center.requests


async def test_disabling_query_window_releases_an_independently_enabled_cron(rotation):
    host = rotation
    await host.settings('PATCH', {'cron_enabled': True, 'cron': '0 4 * * *', 'timezone': 'UTC',
                                  'after_query_enabled': True, 'delay_minutes': 30})
    assert OLD in await host.say('账号 账号A', user='MEMBERA')
    await host.tick(timestamp(4))
    assert not host.center.requests
    await host.settings('PATCH', {'after_query_enabled': False})
    await host.tick(timestamp(4, 1))
    assert host.center.changes == 1
    assert [task['trigger'] for task in await host.tasks.list('bot-a')] == ['cron']
