"""Automatic rotation through the authenticated settings and real Ninja3 query."""

import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest
from account_host import account_host as account_host  # noqa: F401
from test_access_control import access_host as access_host  # noqa: F401
from test_ninja3 import ninja as ninja  # noqa: F401
from test_ninja3_password_tasks import OLD
from test_ninja3_password_tasks import changing as changing  # noqa: F401
from test_ninja3_password_tasks import forbid_game_network as forbid_game_network  # noqa: F401

from plugins.ninja3.storage import ROTATION_COLLECTION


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


def december(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC).timestamp()


@pytest.mark.parametrize('newer', [
    {'cron': '0 4 * * *'},
    {'cron': '0 3 * * 5'},
    {'timezone': 'Asia/Tokyo'},
])
async def test_prefilled_opt_in_rejects_a_newer_schedule_or_timezone(rotation, newer):
    host = rotation
    path = f'/api/ext/ninja3/accounts/{host.account["id"]}/rotation'
    _, response = await host.settings()
    displayed = response['data']
    prefill = quote(json.dumps([displayed['cron'], displayed['timezone'], displayed['cron_defaulted']]))
    assert (await host.settings('PATCH', newer))[0] == 200
    before = await host.settings()

    rejected = await host.http.request(
        'PATCH', path, params={'bot': 'bot-a'}, json={'cron_enabled': True, 'cron': displayed['cron']},
        headers={'Cookie': 'elaina_session=group-test', 'X-Ninja3-Rotation-Prefill': prefill},
    )

    assert rejected.status == 409
    assert '重新加载' in (await rejected.json())['error']
    assert await host.settings() == before


@pytest.mark.parametrize(('zone', 'utc_hour'), [('Asia/Shanghai', 19), ('Asia/Tokyo', 18)])
async def test_default_schedule_requires_opt_in_and_matches_local_friday(rotation, zone, utc_hour):
    host = rotation
    if zone == 'Asia/Tokyo':
        assert (await host.settings('PATCH', {'timezone': zone, 'delay_minutes': 19}))[0] == 200
    before = await host.ninja().store.get('bot-a', ROTATION_COLLECTION, host.account['id'])
    data = (await host.settings())[1]['data']
    assert data['cron'] == '0 3 * * 5' and data['timezone'] == zone
    for when in (december(3, utc_hour) - 60, december(3, utc_hour), december(3, utc_hour) + 60):
        await host.tick(when)
    assert not host.center.requests
    assert await host.ninja().store.get('bot-a', ROTATION_COLLECTION, host.account['id']) == before

    assert (await host.settings('PATCH', {'cron_enabled': True}))[0] == 422
    assert await host.ninja().store.get('bot-a', ROTATION_COLLECTION, host.account['id']) == before
    assert (await host.settings('PATCH', {'cron_enabled': True, 'cron': data['cron']}))[0] == 200
    stored = await host.ninja().store.get('bot-a', ROTATION_COLLECTION, host.account['id'])
    assert stored['settings']['cron'] == '0 3 * * 5'
    for day, changes in ((9, 0), (10, 1), (11, 1), (17, 2)):
        await host.tick(december(day, utc_hour))
        await host.tick(december(day, utc_hour) + 5)
        assert host.center.changes == changes
    assert [task['trigger'] for task in await host.tasks.list('bot-a')] == ['cron', 'cron']


async def test_default_schedule_does_not_catch_up_after_plugin_reload(rotation, monkeypatch):
    host = rotation
    assert (await host.settings('PATCH', {'cron_enabled': True, 'cron': '0 3 * * 5'}))[0] == 200
    await host.tick(december(3, 18, 59))
    monkeypatch.setenv('NINJA3_INTENT_KEY_FILE', str(host.key_file))
    protocol = host.tasks.protocol
    assert await host.plugins.reload('ninja3')
    host.tasks = host.ninja().password_tasks
    host.tasks.protocol = protocol
    host.ninja().clock = lambda: host.now[0]
    host.ninja().rotation.started_at = december(3, 19, 1)
    await host.tick(december(3, 19, 1))
    assert not host.center.requests


async def test_view_and_reload_keep_the_window_and_deferred_default_slot(rotation, monkeypatch):
    host = rotation
    assert (await host.settings('PATCH', {
        'cron_enabled': True, 'cron': '0 3 * * 5', 'after_query_enabled': True, 'delay_minutes': 10,
    }))[0] == 200
    await host.tick(december(3, 18, 59))
    assert OLD in await host.say('账号 账号A', user='MEMBERA')
    await host.tick(december(3, 19))
    store, account = host.ninja().store, host.account['id']
    original = await store.get('bot-a', ROTATION_COLLECTION, account)
    assert original['deferred_cron'] == december(3, 19, 9)
    assert (await host.settings())[1]['data']['pending_at'] == december(3, 19, 9)
    monkeypatch.setenv('NINJA3_INTENT_KEY_FILE', str(host.key_file))
    protocol = host.tasks.protocol
    assert await host.plugins.reload('ninja3')
    host.tasks = host.ninja().password_tasks
    host.tasks.protocol = protocol
    host.ninja().clock = lambda: host.now[0]
    host.ninja().rotation.started_at = december(3, 19, 1)
    await host.tick(december(3, 19, 1))
    assert await host.ninja().store.get('bot-a', ROTATION_COLLECTION, account) == original
    assert not host.center.requests
    await host.tick(december(3, 19, 9))
    await host.tick(december(3, 19, 10))
    assert host.center.changes == 1
    assert [task['trigger'] for task in await host.tasks.list('bot-a')] == ['after_query']


@pytest.mark.parametrize('cron', [None, '', ' \t '])
async def test_legacy_disabled_missing_schedule_prefills_without_rewriting(rotation, cron):
    host = rotation
    old = {'cron_enabled': False, 'timezone': 'Asia/Tokyo', 'after_query_enabled': True, 'delay_minutes': 21}
    if cron is not None:
        old['cron'] = cron
    store, account = host.ninja().store, host.account['id']
    await store.put('bot-a', ROTATION_COLLECTION, account, {'settings': old})
    assert (await host.ninja_api('PATCH', f'accounts/{account}', {'enabled': False}))[0] == 200
    assert (await host.settings())[1]['data'] == {**old, 'cron': '0 3 * * 5', 'cron_defaulted': True, 'pending_at': None}
    assert (await store.get('bot-a', ROTATION_COLLECTION, account))['settings'] == old
    await host.tick(december(3, 18))
    assert not host.center.requests


@pytest.mark.parametrize('plan', [{}, {'cron': None}, {'cron': ''}, {'cron': ' \t '}])
async def test_patch_without_cron_preserves_the_exact_stored_plan(rotation, plan):
    host = rotation
    store, account = host.ninja().store, host.account['id']
    original = {'settings': {'cron_enabled': False, **plan}}
    await store.put('bot-a', ROTATION_COLLECTION, account, original)
    assert (await host.settings('PATCH', {'cron_enabled': True}))[0] == 422
    assert await store.get('bot-a', ROTATION_COLLECTION, account) == original
    assert (await host.settings('PATCH', {'delay_minutes': 23}))[0] == 200
    assert await store.get('bot-a', ROTATION_COLLECTION, account) == {
        'settings': {**original['settings'], 'delay_minutes': 23},
    }


@pytest.mark.parametrize('timezone', [None, '', 'Invalid/Timezone', 'Invalid/\nTimezone'])
async def test_invalid_timezone_can_be_left_in_place_while_editing_or_disabling(rotation, timezone):
    host = rotation
    store, account = host.ninja().store, host.account['id']
    saved = {'cron_enabled': True, 'cron': '0 3 * * 5', 'timezone': timezone}
    await store.put('bot-a', ROTATION_COLLECTION, account, {'settings': saved})
    status, reply = await host.settings()
    assert status == 200 and reply['data']['timezone'] == timezone
    assert 'IANA' in reply['data']['schedule_error']
    assert (await host.settings('PATCH', {'delay_minutes': 23}))[0] == 200
    assert (await host.settings('PATCH', {'cron_enabled': False}))[0] == 200
    assert (await host.settings('PATCH', {'cron_enabled': True}))[0] == 422
    assert (await host.settings('PATCH', {'cron_enabled': True, 'cron': '0 4 * * *'}))[0] == 422
    assert await store.get('bot-a', ROTATION_COLLECTION, account) == {
        'settings': {**saved, 'cron_enabled': False, 'delay_minutes': 23},
        'cron_since': host.now[0],
    }
    status, reply = await host.settings('PATCH', {'timezone': 'UTC', 'cron_enabled': True})
    assert status == 200 and reply['data']['timezone'] == 'UTC'
    assert reply['data']['cron_enabled'] and 'schedule_error' not in reply['data']


@pytest.mark.parametrize('settings', [
    {'cron_enabled': True},
    {'cron_enabled': True, 'cron': ' \t '},
    {'cron_enabled': True, 'cron': '@daily'},
    {'cron_enabled': True, 'cron': '0 3 * * 5', 'timezone': 'Moon/Base'},
    {'cron_enabled': True, 'cron': '0 3 * * 5', 'timezone': None},
])
async def test_invalid_saved_schedule_is_reported_and_never_used(rotation, settings):
    host = rotation
    store, account = host.ninja().store, host.account['id']
    original = {'settings': settings, 'deferred_cron': december(3, 19)}
    await store.put('bot-a', ROTATION_COLLECTION, account, original)
    assert (await host.settings())[1]['data']['schedule_error']
    assert (await host.settings('PATCH', {'cron_enabled': True}))[0] == 422
    await host.tick(december(3, 19))
    assert not host.center.requests
    assert await store.get('bot-a', ROTATION_COLLECTION, account) == original


@pytest.mark.parametrize('settings', [
    {'cron_enabled': False, 'cron': '0 3 * * 5'},
    {'cron_enabled': True, 'cron': '0 3 * * 5', 'timezone': ''},
])
async def test_ineligible_deferred_schedule_is_not_submitted_on_each_poll(rotation, monkeypatch, settings):
    host = rotation
    store, account = host.ninja().store, host.account['id']
    original = {'settings': settings, 'deferred_cron': december(3, 19)}
    await store.put('bot-a', ROTATION_COLLECTION, account, original)
    start = AsyncMock(wraps=host.tasks.start_automatic)
    monkeypatch.setattr(host.tasks, 'start_automatic', start)
    await host.tick(december(3, 19))
    await host.tick(december(3, 19) + 5)
    start.assert_not_awaited()
    assert await store.get('bot-a', ROTATION_COLLECTION, account) == original


async def test_patch_keeps_custom_schedule_until_explicitly_cleared(rotation):
    host = rotation
    assert (await host.settings('PATCH', {'cron_enabled': True, 'cron': '0 4 * * *'}))[0] == 200
    assert (await host.settings('PATCH', {'delay_minutes': 23}))[1]['data']['cron'] == '0 4 * * *'
    before = await host.settings()
    assert (await host.settings('PATCH', {'cron': ''}))[0] == 422
    assert await host.settings() == before
    await host.tick(december(3, 19))
    assert not host.center.requests
    await host.tick(december(3, 20))
    assert host.center.changes == 1
    assert (await host.settings('PATCH', {'cron_enabled': False}))[1]['data']['cron'] == '0 4 * * *'
    assert (await host.settings('PATCH', {'cron': '', 'cron_enabled': True}))[0] == 422
    assert (await host.settings('PATCH', {'cron': ' '}))[1]['data']['cron'] == '0 3 * * 5'
    assert (await host.settings())[1]['data'] == {
        'cron_enabled': False, 'cron': '0 3 * * 5', 'timezone': 'Asia/Shanghai',
        'after_query_enabled': False, 'delay_minutes': 23, 'pending_at': None, 'cron_defaulted': True,
    }
    stored = await host.ninja().store.get('bot-a', ROTATION_COLLECTION, host.account['id'])
    assert stored['settings']['cron'] == ''


async def test_cron_uses_account_timezone_and_deduplicates_the_minute(rotation):
    host = rotation
    assert (await host.settings(authenticated=False))[0] == 401
    status, reply = await host.settings()
    assert status == 200 and reply['data'] == {
        'cron_enabled': False, 'cron': '0 3 * * 5', 'timezone': 'Asia/Shanghai',
        'after_query_enabled': False, 'delay_minutes': 10, 'pending_at': None, 'cron_defaulted': True,
    }
    assert await host.ninja().store.all('bot-a', ROTATION_COLLECTION) == []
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
    {'cron_enabled': True, 'cron': ' '}, {'cron': '@daily'}, {'cron': '0 0 * * * *'}, {'cron': '60 0 * * *'},
    {'timezone': 'Moon/Base'}, {'timezone': None}, {'delay_minutes': 0}, {'delay_minutes': True}, {'after_query_enabled': 'true'},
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
