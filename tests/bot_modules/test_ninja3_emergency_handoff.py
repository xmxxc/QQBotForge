"""Exercise the emergency handoff with two SQLite connections and no sockets."""

import asyncio
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from plugins.ninja3.emergency import EmergencyError, EmergencyMode
from plugins.ninja3.password_protocol import ChangeResult, ErrorCode, RemoteStatus, Stage
from plugins.ninja3.password_tasks import IntentCipher, PasswordTasks
from plugins.ninja3.service import Ninja3
from plugins.ninja3.storage import ExtensionStore

BOT = 'bot-a'
FIRST_LOGIN = '16600000000'
SECOND_LOGIN = '16600020000'
REBOUND_LOGIN = '16600010000'
OLD_PASSWORD = 'test-only-old-password'


@pytest.fixture
async def handoff(tmp_path):
    store = ExtensionStore(tmp_path / 'ninja3.db')
    peer = ExtensionStore(store.path)
    key = tmp_path / 'test-intent.key'
    key.write_bytes(Fernet.generate_key())
    key.chmod(0o600)
    submissions, receipts = [], []

    async def change(values, *, before_submit):
        await before_submit()
        submissions.append(values.phone)
        return ChangeResult(Stage.SUBMIT, RemoteStatus.REPORTED_SUCCESS, ErrorCode.NONE)

    async def notify_task(_bot, _task):
        return 'sent'

    async def notify_emergency(_bot, state):
        receipts.append(Ninja3.emergency_summary(state))
        return 'sent'

    tasks = PasswordTasks(store, cipher=IntentCipher(str(key)), protocol=change, notify=notify_task)
    mode = EmergencyMode(store, tasks, notify=notify_emergency)
    try:
        await tasks.initialize()
        await mode.initialize()
        await store.put(BOT, 'accounts', 'first', {'id': 'first', 'name': '账号 A', 'login': FIRST_LOGIN, 'password': OLD_PASSWORD})
        yield SimpleNamespace(mode=mode, peer=peer, submissions=submissions, receipts=receipts)
    finally:
        await mode.shutdown()
        await tasks.shutdown()
        peer.close()
        store.close()


async def wait_for_round(mode):
    await asyncio.wait_for(asyncio.gather(*mode.runners.values()), 5)
    return await mode.status(BOT)


@pytest.mark.parametrize('timing', ['pending', 'selected'])
async def test_emergency_checks_confirmed_identity_when_handing_off_each_account(handoff, monkeypatch, timing):
    mode, peer = handoff.mode, handoff.peer
    await peer.put(BOT, 'accounts', 'second', {'id': 'second', 'name': '账号 B', 'login': SECOND_LOGIN, 'password': OLD_PASSWORD})
    first_started, finish_first = asyncio.Event(), asyncio.Event()
    second_selected, claim_second = asyncio.Event(), asyncio.Event()
    protocol = mode.tasks.protocol
    confirm = mode.tasks.confirm

    async def pause_first(values, *, before_submit):
        async def pause_after_mark():
            await before_submit()
            if values.phone == FIRST_LOGIN:
                first_started.set()
                await finish_first.wait()

        return await protocol(values, before_submit=pause_after_mark)

    async def pause_second_confirm(bot, key, actor, **kwargs):
        task = await mode.tasks.get(bot, key)
        if task['account'] == 'second':
            second_selected.set()
            await claim_second.wait()
        return await confirm(bot, key, actor, **kwargs)

    monkeypatch.setattr(mode.tasks, 'protocol', pause_first)
    if timing == 'selected':
        monkeypatch.setattr(mode.tasks, 'confirm', pause_second_confirm)
    expected, accounts = await mode.review_entry(BOT)
    entered = await mode.enter(BOT, expected=expected, expected_accounts=accounts)
    try:
        await asyncio.wait_for(first_started.wait(), 5)
        if timing == 'selected':
            finish_first.set()
            await asyncio.wait_for(second_selected.wait(), 5)
        old = await peer.get(BOT, 'accounts', 'second')
        await peer.put(BOT, 'accounts', 'second', {**old, 'login': REBOUND_LOGIN}, base=old)
        rebound = await peer.get(BOT, 'accounts', 'second')
    finally:
        finish_first.set()
        claim_second.set()
    state = await wait_for_round(mode)
    first, skipped = state['accounts']
    assert state['phase'] == 'complete' and first['status'] == 'success'
    assert (skipped['status'], skipped['reason']) == ('not_submitted', 'account_changed')
    assert (skipped['task'] is None) == (timing == 'pending')
    if timing == 'pending':
        assert not any(task['account'] == 'second' for task in await mode.tasks.list(BOT))
    assert handoff.submissions == [FIRST_LOGIN]
    receipt = handoff.receipts[-1]
    assert '没有改' in receipt and '重新选择并确认' in receipt
    assert 'identity_version' not in str(entered) and 'identity_version' not in str(state)
    for private in (rebound['identity_version'], REBOUND_LOGIN, OLD_PASSWORD):
        assert private not in receipt and private not in str(state)


@pytest.mark.parametrize('committed', [False, True], ids=['handoff-queued', 'reservation-committed'])
async def test_emergency_shutdown_drains_entry_handoff(handoff, monkeypatch, committed):
    mode = handoff.mode
    reserved, release = asyncio.Event(), asyncio.Event()
    atomic = mode.store.atomic

    async def pause_after_commit(action):
        result = await atomic(action)
        if not reserved.is_set():
            reserved.set()
            await release.wait()
        return result

    if committed:
        monkeypatch.setattr(mode.store, 'atomic', pause_after_commit)
    else:
        await mode._lock(BOT).acquire()

    entry = asyncio.create_task(mode.enter(BOT))
    try:
        if committed:
            await asyncio.wait_for(reserved.wait(), 5)
        else:
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        shutdown = asyncio.create_task(mode.shutdown())
        await asyncio.sleep(0)
    finally:
        release.set()
        if not committed:
            mode._lock(BOT).release()
    await asyncio.wait_for(shutdown, 5)
    if committed:
        assert (await asyncio.wait_for(entry, 5))['phase'] == 'interrupted'
    else:
        with pytest.raises(EmergencyError):
            await asyncio.wait_for(entry, 5)
    assert not handoff.submissions

    peer = EmergencyMode(handoff.peer, mode.tasks, notify=mode.notify)
    try:
        state = await peer.status(BOT)
        assert state['phase'] == ('interrupted' if committed else 'idle')
        assert peer.current(BOT) is not committed
        await peer.initialize()
        if committed:
            assert (await peer.exit(BOT))['phase'] == 'exited'
        assert peer.current(BOT)
    finally:
        await peer.shutdown()


async def test_emergency_shutdown_clears_a_scheduled_runner_before_it_claims(handoff, monkeypatch):
    mode = handoff.mode

    async def paused_runner(*_args):
        await asyncio.Event().wait()

    monkeypatch.setattr(mode, '_run', paused_runner)
    assert (await mode.enter(BOT))['phase'] == 'starting'
    await mode.shutdown()
    peer = EmergencyMode(handoff.peer, mode.tasks, notify=mode.notify)
    assert (await peer.status(BOT))['phase'] == 'interrupted'
    assert not peer.current(BOT) and not handoff.submissions
    assert (await peer.exit(BOT))['phase'] == 'exited'


@pytest.mark.parametrize('had_selection', [False, True], ids=['legacy-pending', 'legacy-selected'])
async def test_emergency_resume_reconfirms_legacy_items_and_keeps_existing_task(handoff, monkeypatch, had_selection):
    mode, peer = handoff.mode, handoff.peer
    await peer.put(BOT, 'accounts', 'second', {'id': 'second', 'name': '账号 B', 'login': SECOND_LOGIN, 'password': OLD_PASSWORD})
    await peer.put(BOT, 'accounts', 'new', {'id': 'new', 'name': '新账号', 'login': '16600030000', 'password': OLD_PASSWORD})
    first = await mode.tasks.select(BOT, 'first', 'backend')
    with monkeypatch.context() as patch:
        patch.setattr(mode.tasks, '_start', lambda _bot, _key: None)
        await mode.tasks.confirm(BOT, first['id'], 'backend')
    await mode.tasks.initialize()
    second = await mode.tasks.select(BOT, 'second', 'emergency:legacy') if had_selection else None
    legacy = {
        'state': 'active', 'phase': 'running', 'generation': 'legacy', 'runner': None,
        'accounts': [
            {'account': 'first', 'name': '账号 A', 'task': first['id'], 'status': 'running'},
            {'account': 'second', 'name': '账号 B', 'task': second['id'] if second else None, 'status': 'running' if second else 'pending'},
        ],
    }
    await peer.atomic(lambda conn: mode._save(conn, BOT, legacy))
    await mode.initialize()
    state, accounts = await mode.review_entry(BOT)
    assert state[-1] == 'interrupted' and not handoff.submissions
    old = await peer.get(BOT, 'accounts', 'second')
    await peer.put(BOT, 'accounts', 'second', {**old, 'login': REBOUND_LOGIN}, base=old)
    with pytest.raises(EmergencyError, match='账号已变化'):
        await mode.enter(BOT, expected=state, expected_accounts=accounts)
    state, accounts = await mode.review_entry(BOT)
    await mode.enter(BOT, expected=state, expected_accounts=accounts)
    result = await wait_for_round(mode)
    existing, resumed = result['accounts']
    assert result['phase'] == 'complete'
    assert existing['task'] == first['id'] and (await mode.tasks.get(BOT, first['id']))['state'] == 'paused'
    assert resumed['status'] == 'success'
    assert handoff.submissions == [REBOUND_LOGIN]
    assert not mode.current(BOT)
    assert (await mode.exit(BOT))['phase'] == 'exited'
