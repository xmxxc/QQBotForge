"""#78 persistent emergency mode through the real Ninja3 message and HTTP paths."""

import asyncio
import os
import re
import sqlite3

import httpx
import pytest
from account_host import account_host as account_host  # noqa: F401
from test_access_control import access_host as access_host  # noqa: F401
from test_ninja3 import ninja as ninja  # noqa: F401
from test_ninja3_password_tasks import CHANGE, LOGIN, OLD
from test_ninja3_password_tasks import changing as changing  # noqa: F401
from test_ninja3_password_tasks import forbid_game_network as forbid_game_network  # noqa: F401

from plugins.ninja3.password_protocol import ErrorCode, VerifyResult


async def wait_emergency(host):
    for _ in range(200):
        runners = list(host.ninja().emergency.runners.values())
        if not runners:
            return
        await asyncio.gather(*runners, return_exceptions=True)
    raise AssertionError('emergency runner did not finish')


async def private_messages(host):
    return [message[2] for message in host.sender.messages if message[1] == 'owner-a']


@pytest.mark.parametrize('key_unreadable', [False, True])
async def test_emergency_key_failure_is_not_submitted_and_reported_privately(changing, monkeypatch, key_unreadable):
    host = changing
    login = 'synthetic-nonphone-login'
    password = 'synthetic-account-password'
    second = await host.setup(name='合成账号B', login=login, password=password)
    key_file = str(host.key_file)
    key_value = host.key_file.read_text()
    os_detail = 'synthetic-private-os-detail'
    if key_unreadable:
        real_open = os.open

        def deny_key(path, *args, **kwargs):
            if path == key_file:
                raise PermissionError(f'{os_detail} {path} {key_value} {login}')
            return real_open(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(os, 'open', deny_key)
            host.tasks.cipher = type(host.tasks.cipher)(key_file)
    else:
        host.key_file.unlink()
        host.tasks.cipher = type(host.tasks.cipher)(key_file)

    await host.event('忍3紧急模式', user='owner-a')
    await wait_emergency(host)
    assert not host.center.requests
    assert await host.say('账号列表', user='MEMBERA') == []
    state = (await host.ninja_api('GET', 'emergency'))[1]['data']
    assert (state['state'], state['phase']) == ('active', 'complete')
    assert [(row['status'], row['reason']) for row in state['accounts']] == [('not_submitted', 'intent_key_unavailable')] * 2
    for row in state['accounts']:
        child = (await host.ninja_api('GET', f'password-tasks/{row["task"]}'))[1]['data']
        assert (child['state'], child['remote']) == ('selected', 'not_submitted')
    receipt = (await private_messages(host))[-1]
    assert '没有改（尚未提交） 2' in receipt and '按后台帮助恢复改密，再单独为该账号换密码' in receipt
    for private in (key_file, key_value, os_detail, LOGIN, OLD, login, password, host.account['id'], second['id'], '账号A', '合成账号B'):
        assert private not in receipt

    await host.plugins.reload('ninja3')
    await host.event('忍3紧急状态', user='owner-a')
    assert '没有改（尚未提交） 2' in (await private_messages(host))[-1]
    assert await host.say('账号列表', user='MEMBERA') == []
    await host.event('忍3退出紧急模式', user='owner-a')
    assert len(await host.say('账号 账号A', user='MEMBERA')) == 3
    assert not host.center.requests


@pytest.mark.parametrize('verified', [True, False], ids=['verified', 'exhausted'])
async def test_emergency_unknown_result_stays_paused_and_points_to_current_verification(changing, verified):
    host = changing
    host.center.change_result = httpx.ReadTimeout('synthetic-response-detail')
    verification_calls = []
    entered, release = asyncio.Event(), asyncio.Event()

    async def verify(values):
        verification_calls.append(values.phone)
        if len(verification_calls) == 2:
            entered.set()
            await release.wait()
            if verified:
                return VerifyResult(True, ErrorCode.NONE)
        return VerifyResult(False, ErrorCode.IDENTITY)

    host.tasks.verifier = verify
    await host.event('忍3紧急模式', user='owner-a')
    await wait_emergency(host)
    assert host.center.changes == 1
    receipt = (await private_messages(host))[-1]
    assert '需要确认（结果未知） 1' in receipt and '核验命令' in receipt and '紧急改密记录' in receipt
    assert '尚未提交' not in receipt and 'synthetic-response-detail' not in receipt
    state = (await host.ninja_api('GET', 'emergency'))[1]['data']
    task = state['accounts'][0]['task']
    assert state['accounts'][0]['status'] == 'unknown'
    assert state['accounts'][0]['verification_status'] == 'available'
    assert task not in receipt
    await host.event(f'忍3核验 {task}', user='owner-a')
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        await host.event('忍3退出紧急模式', user='owner-a')
        assert '仍在进行' in (await private_messages(host))[-1]
        assert (await host.ninja_api('GET', 'emergency'))[1]['data']['state'] == 'active'
        await host.event('忍3紧急状态', user='owner-a')
        receipt = (await private_messages(host))[-1]
        assert '核验处理中 1' in receipt and '忍3核验' not in receipt
    finally:
        release.set()
    await host.finished()
    await host.event('忍3退出紧急模式', user='owner-a')
    assert (await host.ninja_api('GET', 'emergency'))[1]['data']['state'] == 'exited'
    await host.event('忍3紧急状态', user='owner-a')
    receipt = (await private_messages(host))[-1]
    assert '紧急换密码' in receipt
    assert ('已改好（已核验） 1' if verified else '需要确认（请人工核对） 1') in receipt
    assert '忍3核验' not in receipt and task not in receipt
    state = (await host.ninja_api('GET', 'emergency'))[1]['data']
    assert state['accounts'][0]['status'] == 'unknown'
    child = (await host.ninja_api('GET', f'password-tasks/{task}'))[1]['data']
    if verified:
        assert '已核验成功 1' in receipt
        assert '暂勿重新改密' not in receipt
        assert state['accounts'][0]['verification_status'] == 'verified'
        assert (child['state'], child['remote'], child['local']) == ('completed', 'verified_success', 'committed')
        assert len(await host.say('账号 账号A', user='MEMBERA')) == 3
    else:
        assert '核验次数已用完 1' in receipt and '人工核对' in receipt
        assert '暂勿重新改密' in receipt
        assert state['accounts'][0]['verification_status'] == 'exhausted'
        assert child['remote'] == 'unknown' and child['verification_attempts'] == 2
        assert await host.say('账号列表', user='MEMBERA') == ['本群暂无开放账号']
    assert host.center.changes == 1 and verification_calls == [LOGIN, LOGIN]


async def test_mixed_emergency_receipt_guides_recovery_without_exiting_or_resubmitting(changing, monkeypatch):
    host = changing
    fake_protocol = host.tasks.protocol
    second = await host.setup(name='合成账号B', login='15500000000')
    host.center.change_result = httpx.ReadTimeout('synthetic-response-detail')
    verification_calls = []

    async def inconclusive(values):
        verification_calls.append(values.phone)
        return VerifyResult(False, ErrorCode.IDENTITY)

    host.tasks.verifier = inconclusive
    attempted = await host.select()
    assert (await host.action(attempted))[0] == 200
    await host.finished()
    assert host.center.changes == 1
    requests = list(host.center.requests)
    saved_key = host.key_file.read_bytes()
    monkeypatch.setenv('NINJA3_INTENT_KEY_FILE', str(host.key_file))
    host.key_file.unlink()
    await host.plugins.reload('ninja3')

    await host.event('忍3紧急模式', user='owner-a', group='group-a')
    await wait_emergency(host)
    state = (await host.ninja_api('GET', 'emergency'))[1]['data']
    assert state['phase'] == 'complete'
    assert {row['account']: row['status'] for row in state['accounts']} == {host.account['id']: 'unknown', second['id']: 'not_submitted'}
    receipt = (await private_messages(host))[-1]
    assert '没有改（尚未提交） 1' in receipt and '需要确认（恢复改密设置后核验） 1' in receipt
    assert '先按后台帮助恢复改密，再单独为该账号换密码' in receipt
    assert '待原有改密设置恢复后核验 1 个账号' in receipt and '查看详情' in receipt
    assert '服务端结果仍未知的账号，在结果明确前暂勿重新改密。' in receipt
    assert '当前可核验' not in receipt
    assert next(row for row in state['accounts'] if row['task'] == attempted['id'])['verification_status'] == 'key_unavailable'
    assert not any(private in receipt for private in (attempted['id'], second['id'], '账号A', '合成账号B', 'synthetic-response-detail'))
    assert not any(message[1] == 'group-a' for message in host.sender.messages)
    assert host.center.requests == requests

    host.key_file.write_bytes(saved_key)
    host.key_file.chmod(0o600)
    await host.plugins.reload('ninja3')
    host.tasks = host.ninja().password_tasks
    host.tasks.protocol = fake_protocol
    host.tasks.verifier = inconclusive
    await host.event('忍3紧急模式', user='owner-a')
    await wait_emergency(host)
    current = (await host.ninja_api('GET', 'emergency'))[1]['data']
    assert current['generation'] == state['generation']
    assert next(row for row in current['accounts'] if row['task'] == attempted['id'])['verification_status'] == 'available'
    assert host.center.requests == requests
    await host.event(f'忍3核验 {attempted["id"]}', user='owner-a')
    await host.finished()
    assert verification_calls == [LOGIN, LOGIN] and host.center.requests == requests
    current = (await host.ninja_api('GET', 'emergency'))[1]['data']
    assert next(row for row in current['accounts'] if row['task'] == attempted['id'])['verification_status'] == 'exhausted'
    await host.event('忍3改密 合成账号B', user='owner-a')
    match = re.search(r'忍3确认 ([0-9a-f]{32})', (await private_messages(host))[-1])
    assert match and host.center.requests == requests
    host.center.identity = {'phone': '+86 155****0000'}
    host.center.change_result = httpx.Response(200, json={'code': 100})
    await host.event(f'忍3确认 {match[1]}', user='owner-a')
    await host.finished()
    recovered = (await host.ninja_api('GET', f'password-tasks/{match[1]}'))[1]['data']
    assert recovered['account'] == second['id'] and recovered['state'] == 'completed'
    assert (await host.ninja_api('GET', f'password-tasks/{attempted["id"]}'))[1]['data']['remote'] == 'unknown'
    assert (await host.ninja_api('GET', 'emergency'))[1]['data']['state'] == 'active'
    assert host.center.changes == 2
    assert await host.say('账号列表', user='MEMBERA') == []


async def test_general_preparation_failure_without_a_reason_keeps_a_safe_fallback(changing, monkeypatch):
    host = changing

    async def fail(*_args, **_kwargs):
        raise RuntimeError('synthetic-private-prepare-error')

    monkeypatch.setattr(host.tasks, 'confirm', fail)
    await host.event('忍3紧急模式', user='owner-a')
    await wait_emergency(host)
    state = (await host.ninja_api('GET', 'emergency'))[1]['data']
    assert state['accounts'][0]['status'] == 'failed' and 'reason' not in state['accounts'][0]
    await host.plugins.reload('ninja3')
    await host.event('忍3紧急状态', user='owner-a')
    receipt = (await private_messages(host))[-1]
    assert '需要确认（结果未能读取） 1' in receipt
    assert all(value not in receipt for value in ('synthetic-private-prepare-error', '密钥不可用', '忍3改密', '忍3核验'))
    assert await host.say('账号列表', user='MEMBERA') == []
    await host.event('忍3退出紧急模式', user='owner-a')
    assert len(await host.say('账号 账号A', user='MEMBERA')) == 3
    assert not host.center.requests


async def test_enter_persists_before_all_account_tasks_and_exit_restores_only_resolved_accounts(changing):
    host = changing
    second = await host.setup(name='账号B', login='16600000000', password='other-old')
    await host.event('忍3紧急模式', user='owner-a')
    status, response = await host.ninja_api('GET', 'emergency')
    assert status == 200 and response['data']['state'] == 'active'
    assert await host.say('账号列表', user='MEMBERA') == []
    await wait_emergency(host)
    result = (await host.ninja_api('GET', 'emergency'))[1]['data']
    assert result['phase'] == 'complete' and len(result['accounts']) == 2
    assert host.center.changes == 2
    assert (await host.tasks.store.get('bot-a', 'accounts', second['id']))['password'] != 'other-old'
    assert not [message for message in host.sender.messages if message[:2] == ('bot-a', 'group-a')]
    assert any('紧急模式' in message for message in await private_messages(host))
    await host.event('忍3退出紧急模式', user='owner-a')
    assert (await host.ninja_api('GET', 'emergency'))[1]['data']['state'] == 'exited'
    assert len(await host.say('账号 账号A', user='MEMBERA')) == 3


async def test_emergency_save_failure_is_fail_closed_until_a_later_owner_retry(changing, monkeypatch):
    host = changing
    emergency = host.ninja().emergency
    real = emergency.store.atomic

    async def fail(_action):
        raise sqlite3.OperationalError('fake emergency write failure')

    monkeypatch.setattr(emergency.store, 'atomic', fail)
    await host.event('忍3紧急模式', user='owner-a')
    assert await host.say('账号列表', user='MEMBERA') == []
    monkeypatch.setattr(emergency.store, 'atomic', real)
    await host.event('忍3紧急模式', user='owner-a')
    await wait_emergency(host)
    assert (await host.ninja_api('GET', 'emergency'))[1]['data']['state'] == 'active'


async def test_running_emergency_blocks_exit_and_restart_does_not_repeat_change(changing):
    host = changing
    host.center.block_path = CHANGE
    await host.event('忍3紧急模式', user='owner-a')
    await host.center.entered.wait()
    await host.event('忍3退出紧急模式', user='owner-a')
    assert any('仍在进行' in message for message in await private_messages(host))
    host.center.release.set()
    await wait_emergency(host)
    changes = host.center.changes
    await host.plugins.reload('ninja3')
    host.tasks = host.ninja().password_tasks
    assert (await host.ninja_api('GET', 'emergency'))[1]['data']['state'] == 'active'
    assert await host.say('账号列表', user='MEMBERA') == []
    await host.event('忍3紧急模式', user='owner-a')
    await wait_emergency(host)
    assert host.center.changes == changes
    await host.event('忍3退出紧急模式', user='owner-a')
    assert (await host.ninja_api('GET', 'emergency'))[1]['data']['state'] == 'exited'


async def test_non_owner_emergency_command_is_silent_and_other_bot_is_unaffected(changing):
    host = changing
    before = len(host.sender.messages)
    await host.event('忍3紧急模式', user='owner-b')
    assert len(host.sender.messages) == before
    assert (await host.ninja_api('GET', 'emergency', bot='bot-b'))[1]['data']['state'] == 'inactive'


async def test_emergency_gate_fails_closed_on_locked_or_unreadable_sqlite(changing, monkeypatch):
    host = changing
    emergency = host.ninja().emergency
    assert emergency.current('bot-a')

    def locked():
        raise sqlite3.OperationalError('database is locked')

    monkeypatch.setattr(emergency, '_read_only', locked)
    assert not emergency.current('bot-a') and emergency.active('bot-a')


async def test_emergency_exit_is_observed_by_a_second_mode_instance(changing):
    host = changing
    emergency = host.ninja().emergency
    await emergency.enter('bot-a')
    peer = type(emergency)(host.tasks.store, host.tasks, notify=emergency.notify)
    await peer.initialize()
    assert not peer.current('bot-a')
    await wait_emergency(host)
    await emergency.exit('bot-a')
    assert peer.current('bot-a')
    await peer.shutdown()


async def test_active_emergency_routes_owner_group_management_responses_privately(changing):
    host = changing
    await host.ninja().emergency.enter('bot-a')
    commands = (
        '忍3改密 账号A',
        '忍3批量改密 账号A',
        '忍3确认 ' + '0' * 32,
        '忍3批量确认 ' + '0' * 32,
        '忍3',
    )
    for command in commands:
        assert await host.say(command, user='owner-a') == []
    await wait_emergency(host)
    await host.ninja().emergency.exit('bot-a')


async def test_emergency_query_gate_covers_unopened_group_and_c2c_paths(changing):
    host = changing
    await host.ninja_api('DELETE', 'groups/group-a')
    await host.ninja().emergency.enter('bot-a')
    assert await host.say('账号列表', user='MEMBERA') == []
    assert await host.say('账号列表', user='owner-a') == []

    before = len(host.sender.messages)
    await host.event('账号列表', user='owner-b')
    assert len(host.sender.messages) == before
    before = len(host.sender.messages)
    await host.event('账号列表', user='owner-a')
    private = host.sender.messages[before:]
    assert private and all(message[1] == 'owner-a' for message in private)
    await wait_emergency(host)
    await host.ninja().emergency.exit('bot-a')


async def test_second_emergency_connection_cannot_exit_during_remote_child_task(changing):
    host = changing
    host.center.block_path = CHANGE
    emergency = host.ninja().emergency
    await emergency.enter('bot-a')
    await host.center.entered.wait()

    from plugins.ninja3.storage import ExtensionStore

    peer_store = ExtensionStore(host.tasks.store.path)
    peer = type(emergency)(peer_store, host.tasks, notify=emergency.notify)
    await peer.initialize()
    await peer.enter('bot-a')
    await asyncio.gather(*list(peer.runners.values()), return_exceptions=True)
    with pytest.raises(ValueError, match='仍在进行'):
        await peer.exit('bot-a')
    host.center.release.set()
    await wait_emergency(host)
    await peer.exit('bot-a')
    assert peer.current('bot-a')
    await peer.shutdown()
    peer_store.close()


async def test_exit_reports_accounts_that_never_started(changing, monkeypatch):
    host = changing
    mode = host.ninja().emergency
    monkeypatch.setattr(mode, '_start', lambda _bot: None)
    await mode.enter('bot-a')
    await host.plugins.reload('ninja3')
    await host.event('忍3退出紧急模式', user='owner-a')
    await host.event('忍3紧急状态', user='owner-a')
    receipt = (await private_messages(host))[-1]
    assert '没有改（还没开始） 1' in receipt
    assert (await host.ninja_api('GET', 'emergency'))[1]['data']['phase'] == 'exited'
    assert not host.center.requests


async def test_cancelled_entry_request_hands_off_the_saved_emergency(changing, monkeypatch):
    host = changing
    emergency = host.ninja().emergency
    committed, release = asyncio.Event(), asyncio.Event()
    atomic = emergency.store.atomic

    async def pause_after_commit(action):
        result = await atomic(action)
        if not committed.is_set():
            committed.set()
            await release.wait()
        return result

    monkeypatch.setattr(emergency.store, 'atomic', pause_after_commit)
    entry = asyncio.create_task(emergency.enter('bot-a'))
    await asyncio.wait_for(committed.wait(), 5)
    entry.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await entry
    await wait_emergency(host)
    result = await emergency.status('bot-a')
    assert result['phase'] == 'complete' and host.center.changes == 1


async def test_emergency_never_submits_for_an_account_rebound_after_entry(changing):
    host = changing
    second = await host.setup(name='合成账号B', login='15500000000')
    emergency = host.ninja().emergency
    host.center.block_path = CHANGE
    await emergency.enter('bot-a')
    try:
        await asyncio.wait_for(host.center.entered.wait(), 5)
        assert (await host.ninja_api('PATCH', f'accounts/{second["id"]}', {'login': LOGIN}))[0] == 200
    finally:
        host.center.release.set()
    await wait_emergency(host)
    result = (await host.ninja_api('GET', 'emergency'))[1]['data']
    item = next(item for item in result['accounts'] if item['account'] == second['id'])
    assert item['status'] == 'not_submitted' and item['reason'] == 'account_changed'
    assert 'identity_version' not in item
    assert not host.tasks.is_paused('bot-a', second['id'])
    assert host.center.changes == 1
    assert '账号已变化' in (await private_messages(host))[-1]


async def test_emergency_distinguishes_a_held_success_from_live_verification(changing, monkeypatch):
    host = changing
    persist = host.tasks._persist_outcome
    blocked = True

    async def fail_result_write(bot, key, runner, changes, **kwargs):
        if blocked and changes.get('remote') == 'reported_success':
            raise sqlite3.OperationalError('synthetic result write failure')
        await persist(bot, key, runner, changes, **kwargs)

    monkeypatch.setattr(host.tasks, '_persist_outcome', fail_result_write)
    await host.ninja_api('POST', 'emergency', {})
    await wait_emergency(host)
    result = (await host.ninja_api('GET', 'emergency'))[1]['data']
    item = result['accounts'][0]
    assert item['pending_save'] and item.get('verification_status') != 'in_progress'
    await host.event('忍3紧急状态', user='owner-a')
    receipt = (await private_messages(host))[-1]
    assert '需要确认（待保存）' in receipt and '正在核验' not in receipt
    blocked = False
    assert (await host.action({'id': item['task']}, 'recover'))[0] == 200
    await host.event('忍3紧急状态', user='owner-a')
    assert '已改好 1' in (await private_messages(host))[-1]
    assert host.center.changes == 1


@pytest.mark.parametrize('after_commit', [False, True], ids=['queued', 'reserved'])
async def test_shutdown_does_not_leave_an_emergency_runner_reserved(changing, monkeypatch, after_commit):
    from plugins.ninja3.storage import ExtensionStore

    host = changing
    emergency = host.ninja().emergency
    if after_commit:
        committed, release = asyncio.Event(), asyncio.Event()
        atomic = emergency.store.atomic

        async def pause_after_commit(action):
            result = await atomic(action)
            if not committed.is_set():
                committed.set()
                await release.wait()
            return result

        monkeypatch.setattr(emergency.store, 'atomic', pause_after_commit)
        entry = asyncio.create_task(emergency.enter('bot-a'))
        await asyncio.wait_for(committed.wait(), 5)
        shutdown = asyncio.create_task(emergency.shutdown())
        await asyncio.sleep(0)
        release.set()
    else:
        async with emergency._lock('bot-a'):
            entry = asyncio.create_task(emergency.enter('bot-a'))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            shutdown = asyncio.create_task(emergency.shutdown())
            await asyncio.sleep(0)

    await asyncio.wait_for(asyncio.gather(entry, shutdown, return_exceptions=True), 5)
    peer_store = ExtensionStore(host.tasks.store.path)
    peer = type(emergency)(peer_store, host.tasks, notify=emergency.notify)
    try:
        await peer.initialize()
        result = await peer.status('bot-a')
        assert result['phase'] == ('interrupted' if after_commit else 'idle')
        assert peer.current('bot-a') is not after_commit
        await peer.exit('bot-a')
        assert peer.current('bot-a')
        assert not host.center.requests
    finally:
        await peer.shutdown()
        peer_store.close()


@pytest.mark.parametrize('after_restart', ['resume_pending', 'resume_selected', 'exit_selected'])
async def test_restart_clears_dead_runner_and_handles_handoff(changing, monkeypatch, after_restart):
    host = changing
    persist_task_id = after_restart != 'resume_pending'
    emergency = host.ninja().emergency
    monkeypatch.setattr(emergency, '_start', lambda _bot: None)
    await emergency.enter('bot-a')
    state = await emergency.status('bot-a')
    account = state['accounts'][0]['account']
    task = None
    if persist_task_id:
        task = await host.tasks.select('bot-a', account, 'emergency:' + state['generation'])

    def handoff(conn):
        current = emergency._read(conn, 'bot-a')
        current['runner'] = 'dead-runner'
        current['runner_pid'] = os.getpid()
        current['phase'] = 'running'
        current['accounts'][0].pop('identity_version', None)
        current['accounts'][0].update(status='running', task=task['id'] if task else None)
        emergency._save(conn, 'bot-a', current)

    await emergency.store.atomic(handoff)
    await host.plugins.reload('ninja3')
    host.tasks = host.ninja().password_tasks
    restarted = host.ninja().emergency
    normalized = await restarted.status('bot-a')
    assert normalized['phase'] == 'interrupted'
    assert all(item['status'] == ('running' if persist_task_id else 'pending') for item in normalized['accounts'])
    if after_restart == 'exit_selected':
        await host.event('忍3退出紧急模式', user='owner-a')
        assert (await restarted.status('bot-a'))['state'] == 'exited'
        assert not host.center.requests
        return
    await restarted.enter('bot-a')
    await wait_emergency(host)
    assert (await restarted.status('bot-a'))['phase'] == 'complete'
    await restarted.exit('bot-a')


async def test_resume_reserves_emergency_before_worker_starts(changing, monkeypatch):
    from plugins.ninja3.storage import ExtensionStore

    host = changing
    original = host.ninja().emergency
    monkeypatch.setattr(original, '_start', lambda _bot: None)
    await original.enter('bot-a')
    await host.plugins.reload('ninja3')
    owner = host.ninja().emergency
    monkeypatch.setattr(owner, '_start', lambda _bot: None)
    previous = owner.transition_state(await owner.status('bot-a'))
    assert previous[2] == 'interrupted'

    peer_store = ExtensionStore(owner.store.path)
    peer = type(owner)(peer_store, owner.tasks, notify=owner.notify)
    try:
        await owner.enter('bot-a', expected=previous)
        await peer.initialize()
        with pytest.raises(ValueError, match='已变化'):
            await peer.exit('bot-a', expected=previous)
        with pytest.raises(ValueError, match='仍在进行'):
            await peer.exit('bot-a')
    finally:
        await peer.shutdown()
        peer_store.close()


async def test_restart_preserves_completed_emergency_phase(changing, monkeypatch):
    host = changing
    emergency = host.ninja().emergency
    monkeypatch.setattr(emergency, '_start', lambda _bot: None)
    await emergency.enter('bot-a')
    await emergency.store.atomic(
        lambda conn: emergency._save(
            conn,
            'bot-a',
            {**emergency._read(conn, 'bot-a'), 'phase': 'complete', 'runner': 'dead-runner', 'runner_pid': os.getpid()},
        )
    )
    await host.plugins.reload('ninja3')
    restarted = host.ninja().emergency
    assert (await restarted.status('bot-a'))['phase'] == 'complete'
    await restarted.exit('bot-a')


async def test_exit_cas_rechecks_a_peer_runner_inside_the_transition(changing, monkeypatch):
    host = changing
    emergency = host.ninja().emergency
    monkeypatch.setattr(emergency, '_start', lambda _bot: None)
    await emergency.enter('bot-a')

    def peer_claim(conn):
        state = emergency._read(conn, 'bot-a')
        state.update(phase='running', runner='peer-runner', runner_pid=os.getpid())
        emergency._save(conn, 'bot-a', state)

    await emergency.store.atomic(peer_claim)
    with pytest.raises(ValueError, match='仍在进行'):
        await emergency.exit('bot-a')

    def clear_peer(conn):
        state = emergency._read(conn, 'bot-a')
        state.update(phase='interrupted', runner=None, runner_pid=None)
        emergency._save(conn, 'bot-a', state)

    await emergency.store.atomic(clear_peer)
    await emergency.exit('bot-a')


async def test_completed_emergency_stays_complete_after_real_runner_and_reload(changing):
    host = changing
    await host.ninja().emergency.enter('bot-a')
    await wait_emergency(host)
    assert (await host.ninja().emergency.status('bot-a'))['phase'] == 'complete'
    changes = host.center.changes
    await host.plugins.reload('ninja3')
    state = await host.ninja().emergency.status('bot-a')
    assert (state['state'], state['phase']) == ('active', 'complete')
    assert host.center.changes == changes
    assert not host.ninja().emergency.current('bot-a')
