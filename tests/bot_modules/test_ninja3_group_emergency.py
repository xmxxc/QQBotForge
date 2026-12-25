"""Offline owner-flow and SQLite coverage for scoped Ninja3 emergency modes."""

import asyncio
import re
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from plugins.ninja3 import service
from plugins.ninja3.emergency import EmergencyError
from plugins.ninja3.password_protocol import ChangeResult, ErrorCode, RemoteStatus, Stage, VerifyResult
from plugins.ninja3.password_tasks import IntentCipher

BOT, OTHER_BOT = 'synthetic-bot', 'other-bot'
A, B, C = 'synthetic-group-a', 'synthetic-group-b', 'synthetic-group-c'
OWNER = 'synthetic-owner'
SHARED, A_ONLY, B_ONLY = 'shared', 'private-a', 'private-b'
LOGINS = {SHARED: '16600000000', A_ONLY: '16600000001', B_ONLY: '16600000002'}
OLD = 'synthetic-old'


def event(group=A, *, bot=BOT, user=OWNER, content='', role='member'):
    raw = {'type': 11, 'scene': 'group', 'chat_type': 1, 'application_id': bot, 'group_openid': group, 'group_member_openid': user}
    return SimpleNamespace(
        appid=bot,
        group_id=group,
        raw_user_id=user,
        user_id=user,
        is_group=True,
        is_direct=False,
        is_channel=False,
        channel_id=None,
        content=content,
        interaction_data=raw,
        set_callback_code=lambda _: None,
        role=role,
    )


class Sender:
    def __init__(self):
        self.replies = []
        self.before_send = None

    async def reply(self, event, content, *, send_check=None, **kwargs):
        if send_check and self.before_send:
            await self.before_send()
        if send_check is None or send_check():
            self.replies.append((event.group_id, content, kwargs))
        return {'id': 'synthetic-message'}

    async def send_to_user(self, user, content):
        return {'id': 'synthetic-private-message'}

    def latest_button(self, accept=True):
        return next(options['buttons'][0][0 if accept else 1]['data'] for _, _, options in reversed(self.replies) if options.get('buttons'))


@pytest.fixture
async def env(tmp_path, monkeypatch):
    sender = Sender()
    owners = {OWNER}
    monkeypatch.setattr(service.cfg, 'get_bot_config', lambda _: {'owner_ids': list(owners)})
    monkeypatch.setattr(service.cfg, 'get_bot_setting', lambda _bot, _key, default: default)
    monkeypatch.setattr(service, 'get_blacklist_map', lambda *_: {})
    monkeypatch.setattr(service.Ninja3, 'plugin_available', staticmethod(lambda _: True))
    clock = SimpleNamespace(value=10)
    acl = SimpleNamespace(
        active=True,
        group_state=lambda: None,  # Owner-only fixture; admin tests use the real group-state module.
        evaluate=lambda *a, **kw: asyncio.sleep(0, {'allowed': True, 'reason': 'explicit'}),
        decision_current=lambda *_: True,
    )
    path = tmp_path / 'ninja3.db'
    key = tmp_path / 'intents.key'
    key.write_bytes(Fernet.generate_key())
    key.chmod(0o600)
    instances = []
    submissions = []

    async def change(values, *, before_submit):
        await before_submit()
        submissions.append(values.phone)
        return ChangeResult(Stage.SUBMIT, RemoteStatus.REPORTED_SUCCESS, ErrorCode.NONE)

    async def open_plugin():
        plugin = service.Ninja3(path, clock=lambda: clock.value, access_provider=lambda: acl, sender_provider=lambda _: sender)
        plugin.password_tasks.cipher = IntentCipher(str(key))
        plugin.password_tasks.protocol = change
        await plugin.initialize()
        instances.append(plugin)
        return plugin

    async def close_plugin(plugin):
        await plugin.emergency.shutdown()
        await plugin.password_tasks.shutdown()
        await plugin.password_batches.shutdown()
        plugin.close()
        instances.remove(plugin)

    plugin = await open_plugin()
    for bot in (BOT, OTHER_BOT):
        for group in (A, B, C):
            await plugin.store.put(bot, 'groups', group, {'group': group, 'enabled': True})
        for account, groups in ((SHARED, [A, B]), (A_ONLY, [A]), (B_ONLY, [B])):
            await plugin.store.put(
                bot,
                'accounts',
                account,
                {
                    'id': account,
                    'login': LOGINS[account],
                    'password': OLD,
                    'enabled': True,
                    'name': account,
                    'open_groups': groups,
                },
            )
    yield SimpleNamespace(
        plugin=plugin,
        sender=sender,
        owners=owners,
        clock=clock,
        change=change,
        submissions=submissions,
        open_plugin=open_plugin,
        close_plugin=close_plugin,
    )
    for plugin in instances[:]:
        await close_plugin(plugin)


async def drain(plugin):
    await asyncio.wait_for(asyncio.gather(*plugin.emergency.runners.values()), 8)


async def start_scope(plugin, group, allowed=lambda: True):
    expected, accounts = await plugin.emergency.review_entry(BOT, group=group)
    return await plugin.emergency.enter(BOT, group=group, expected=expected, expected_accounts=accounts, allowed=allowed)


async def exit_scope(plugin, group):
    result = await plugin.emergency.status(BOT, group=group)
    return await plugin.emergency.exit(BOT, group=group, expected=plugin.emergency.transition_state(result), allowed=lambda: True)


async def click(env, token=None, **kwargs):
    group = kwargs.pop('group', A)
    await env.plugin.on_interaction(event(group, content=token or env.sender.latest_button(), **kwargs))


async def test_group_cards_reconfirm_changed_snapshot_and_bind_bot_group_actor_and_expiry(env):
    p, sender = env.plugin, env.sender
    for member, role in [('synthetic-member', 'owner'), ('synthetic-admin', 'admin'), ('synthetic-user', 'member')]:
        await p.group_emergency_action(event(user=member, role=role), 'enter')
    assert not sender.replies
    await p.group_emergency_action(event(), 'enter')
    first = sender.latest_button()
    prompt = sender.replies[-1][1]
    assert '2 个账号' in prompt and '其中 1 个账号也在其他群使用' in prompt and '旧密码会失效' in prompt
    assert all(value not in prompt for value in (B, SHARED, LOGINS[SHARED], OLD))
    await click(env, first, group=B)
    await click(env, first, bot=OTHER_BOT)
    await click(env, first, user='synthetic-admin')
    assert p.emergency.current(BOT, A) and p.emergency.current(OTHER_BOT, A)
    account = await p.store.get(BOT, 'accounts', A_ONLY)
    await p.store.put(BOT, 'accounts', A_ONLY, {**account, 'enabled': False})
    await click(env, first)
    fresh = sender.latest_button()
    assert fresh != first and p.emergency.current(BOT, A)
    assert '1 个账号' in sender.replies[-1][1]
    await click(env, sender.latest_button(accept=False))
    await click(env, fresh)
    assert p.emergency.current(BOT, A)
    await p.group_emergency_action(event(), 'enter')
    env.clock.value += 301
    await click(env)
    assert p.emergency.current(BOT, A)
    env.owners.clear()
    await click(env)
    assert not env.submissions


async def test_group_scope_change_at_write_refreshes_only_confirmation(env, monkeypatch):
    p, sender = env.plugin, env.sender
    returned = []
    original_enter = p.emergency.enter

    async def remove_account_before_entry(*args, **kwargs):
        account = await p.store.get(BOT, 'accounts', A_ONLY)
        await p.store.put(BOT, 'accounts', A_ONLY, {**account, 'enabled': False})
        return await original_enter(*args, **kwargs)

    async def return_to_menu(click):
        returned.append(click)

    monkeypatch.setattr(p.emergency, 'enter', remove_account_before_entry)
    await p.group_emergency_action(event(), 'enter', after=return_to_menu)
    original = sender.latest_button()
    await click(env, original)
    assert sender.latest_button() != original
    assert '1 个账号' in sender.replies[-1][1]
    assert returned == []
    assert p.emergency.current(BOT, A)
    assert not env.submissions
    await click(env, sender.latest_button(accept=False))
    assert len(returned) == 1


async def test_owner_empty_entry_and_confirmed_exit_after_group_closes(env):
    p, sender = env.plugin, env.sender
    await p.group_emergency_action(event(C), 'enter')
    await click(env, group=C)
    await drain(p)
    assert not p.emergency.current(BOT, C) and p.emergency.current(BOT, A)
    assert not env.submissions
    await p.store.put(BOT, 'groups', C, {'group': C, 'enabled': False})
    await p.group_emergency_action(event(C), 'exit')
    await click(env, sender.latest_button(accept=False), group=C)
    assert not p.emergency.current(BOT, C)
    await p.group_emergency_action(event(C), 'exit')
    exit_token = sender.latest_button()
    await click(env, exit_token, group=C)
    assert p.emergency.current(BOT, C) and not (await p.store.get(BOT, 'groups', C))['enabled']
    await click(env, exit_token, group=C)
    assert (await p.emergency.status(BOT, group=C))['state'] == 'exited'


@pytest.mark.parametrize('global_first', [True, False])
async def test_group_and_global_rounds_share_tasks_and_exit_independently(env, global_first):
    p = env.plugin
    submitting, finish = asyncio.Event(), asyncio.Event()

    async def blocked(values, *, before_submit):
        async def gate():
            await before_submit()
            submitting.set()
            await finish.wait()

        return await env.change(values, before_submit=gate)

    p.password_tasks.protocol = blocked
    await start_scope(p, None if global_first else A)
    try:
        await asyncio.wait_for(submitting.wait(), 5)
        if not global_first:
            assert not p.emergency.current(BOT, A) and p.emergency.current(BOT, B)
            assert p.account_paused(BOT, SHARED, group=B)
            assert not p.account_paused(BOT, B_ONLY, group=B)
        await asyncio.gather(start_scope(p, B), start_scope(p, A if global_first else None))
        for group in (None, A, B):
            with pytest.raises(EmergencyError, match='仍在进行|紧急模式已变化'):
                await exit_scope(p, group)
        assert p.emergency.current(OTHER_BOT, A)
    finally:
        finish.set()
    await drain(p)
    results = [await p.emergency.status(BOT, group=group) for group in (None, A, B)]
    assert len({next(i['task'] for i in result['accounts'] if i['account'] == SHARED) for result in results}) == 1
    assert sorted(env.submissions) == sorted(LOGINS.values())
    assert [len(result['accounts']) for result in results] == [3, 2, 2]
    assert all(i['current_status'] == 'success' for result in results for i in result['accounts'])
    if global_first:
        await exit_scope(p, None)
        assert p.emergency.current(BOT, C) and not p.emergency.current(BOT, A) and not p.emergency.current(BOT, B)
        await exit_scope(p, A)
    else:
        await exit_scope(p, A)
        assert not p.emergency.current(BOT, A) and not p.emergency.current(BOT, C)
        await exit_scope(p, None)
    assert p.emergency.current(BOT, A) and not p.emergency.current(BOT, B)
    await exit_scope(p, B)
    assert not p.account_paused(BOT, SHARED, group=B)


@pytest.mark.parametrize('reason', ['owner-left', 'bot-left', 'owner-revoked', 'new-sharing', 'disabled', 'reopened-account', 'reopened-group'])
async def test_submission_rechecks_authority_and_scope_after_task_prepares(env, reason):
    p = env.plugin
    waiting, submit = asyncio.Event(), asyncio.Event()

    async def blocked(values, *, before_submit):
        if values.phone == LOGINS[SHARED]:
            waiting.set()
            await submit.wait()
        return await env.change(values, before_submit=before_submit)

    p.password_tasks.protocol = blocked
    await p.group_emergency_action(event(), 'enter')
    await click(env)
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        if reason == 'owner-revoked':
            env.owners.clear()
        elif reason in {'owner-left', 'bot-left'}:
            await p.on_group_lifecycle(
                SimpleNamespace(
                    appid=BOT,
                    group_openid=A,
                    member_openid=OWNER,
                    event_type='GROUP_MEMBER_REMOVE' if reason == 'owner-left' else 'GROUP_DEL_ROBOT',
                )
            )
        elif reason == 'reopened-group':
            await p.store.put(BOT, 'groups', A, {'group': A, 'enabled': True, 'scope_version': 'reopened'})
        elif reason == 'reopened-account':
            account = await p.store.get(BOT, 'accounts', SHARED)
            for enabled in (False, True):
                await p.store._put_account(BOT, SHARED, {**account, 'enabled': enabled})
        else:
            account = await p.store.get(BOT, 'accounts', SHARED)
            if reason == 'new-sharing':
                account['open_groups'].append(C)
            else:
                account['enabled'] = False
            await p.store.put(BOT, 'accounts', SHARED, account)
    finally:
        submit.set()
    await drain(p)
    status = await p.emergency.status(BOT, group=A)
    assert not p.emergency.current(BOT, A)
    assert LOGINS[SHARED] not in env.submissions
    assert not p.password_tasks.is_paused(BOT, SHARED)
    if reason in {'new-sharing', 'disabled', 'reopened-account', 'reopened-group'}:
        assert status['accounts'][0]['reason'] == 'account_scope_changed'
        assert env.submissions == ([] if reason == 'reopened-group' else [LOGINS[A_ONLY]])
    else:
        assert status['phase'] == 'interrupted' and not env.submissions
        assert status['error'] == 'authority_lost'


async def test_revoking_one_scope_keeps_another_scope_authorized_for_shared_task(env):
    p = env.plugin
    waiting, submit = asyncio.Event(), asyncio.Event()
    allowed = True

    async def blocked(values, *, before_submit):
        if values.phone == LOGINS[SHARED]:
            waiting.set()
            await submit.wait()
        return await env.change(values, before_submit=before_submit)

    p.password_tasks.protocol = blocked
    await start_scope(p, A, allowed=lambda: allowed)
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        await start_scope(p, B)
        allowed = False
    finally:
        submit.set()
    await drain(p)
    a = await p.emergency.status(BOT, group=A)
    b = await p.emergency.status(BOT, group=B)
    assert a['phase'] == 'interrupted' and b['phase'] == 'complete'
    assert a['accounts'][0]['task'] == b['accounts'][0]['task']
    assert env.submissions == [LOGINS[SHARED], LOGINS[B_ONLY]]
    assert not p.emergency.current(BOT, A) and not p.emergency.current(BOT, B)


async def test_list_text_callback_and_last_send_share_group_pause(env):
    p, sender = env.plugin, env.sender
    await p.query(event(A, user='member'))
    button = sender.latest_button()
    assert re.fullmatch(r'n3:[0-9a-f]{32}:1', button)

    # Enter during Sender preparation for the password, after the first two sends.
    async def enter_as_send_prepares():
        if len(sender.replies) == 2:
            sender.before_send = None
            await start_scope(p, A)

    sender.before_send = enter_as_send_prepares
    sender.replies.clear()
    await p.query(event(A, user='member'), SHARED)
    assert any(LOGINS[SHARED] in str(reply) for reply in sender.replies)
    assert not any(OLD in str(reply) for reply in sender.replies)
    await drain(p)
    count = len(sender.replies)
    await p.query(event(A, user='member'), SHARED)
    await p.query(event(A, user='member'))
    await p.on_interaction(event(A, user='member', content=button))
    assert all(reply[1] == '菜单已失效，再发一次“账号列表”吧。' for reply in sender.replies[count:])
    await p.query(event(B, user='member'), B_ONLY)
    assert any(OLD in str(reply) for reply in sender.replies[count:])
    sender.replies.clear()
    await p.query(event(B, user='member'), SHARED)
    assert any(LOGINS[SHARED] in str(reply) for reply in sender.replies)
    assert not any(OLD in str(reply) for reply in sender.replies)


async def test_restart_verifies_original_submission_and_keeps_group_paused(env):
    p = env.plugin
    submitted = asyncio.Event()

    async def interrupted(values, *, before_submit):
        await before_submit()
        env.submissions.append(values.phone)
        submitted.set()
        await asyncio.Event().wait()

    p.password_tasks.protocol = interrupted
    await start_scope(p, A)
    await asyncio.wait_for(submitted.wait(), 5)
    snapshot = await p.emergency.status(BOT, group=A)
    key = snapshot['accounts'][0]['task']
    await env.close_plugin(p)
    q = await env.open_plugin()
    resumed = await q.emergency.status(BOT, group=A)
    assert resumed['phase'] == 'interrupted' and not q.emergency.current(BOT, A)
    assert q.password_tasks.is_paused(BOT, SHARED) and q.emergency.current(BOT, B)
    calls = []
    verifying, verified = asyncio.Event(), asyncio.Event()

    async def verify(values):
        calls.append(values.phone)
        verifying.set()
        await verified.wait()
        return VerifyResult(True, ErrorCode.NONE)

    q.password_tasks.verifier = verify
    await q.group_emergency_action(event(), 'enter')
    assert '确认继续' in env.sender.replies[-1][2]['buttons'][0][0]['text']
    env.plugin = q
    await click(env)
    try:
        await asyncio.wait_for(verifying.wait(), 5)
        with pytest.raises(EmergencyError, match='仍在进行或核验'):
            await exit_scope(q, A)
    finally:
        verified.set()
    await drain(q)
    result = await q.emergency.status(BOT, group=A)
    assert result['accounts'][0]['task'] == key
    assert calls == [LOGINS[SHARED]]
    assert env.submissions == [LOGINS[SHARED], LOGINS[A_ONLY]]
    assert not q.emergency.current(BOT, A)
    assert not q.password_tasks.is_paused(BOT, SHARED)


async def test_confirm_failure_reports_unsubmitted_account_and_keeps_group_paused(env, monkeypatch):
    p = env.plugin

    async def fail(*_args, **_kwargs):
        raise RuntimeError('synthetic-private-prepare-error')

    monkeypatch.setattr(p.password_tasks, 'confirm', fail)
    await p.group_emergency_action(event(), 'enter')
    await click(env)
    await drain(p)
    status = await p.emergency.status(BOT, group=A)
    assert status['phase'] == 'complete'
    assert all(item['status'] == 'failed' and 'reason' not in item for item in status['accounts'])
    assert not env.submissions and not p.emergency.current(BOT, A)


async def test_restart_two_groups_resume_one_by_one_without_resubmitting(env):
    p = env.plugin
    reached, gate = asyncio.Event(), asyncio.Event()
    count = 0
    real_select = p.password_tasks.select

    async def blocked_select(bot, account, actor, *, guard=None):
        nonlocal count
        count += 1
        if count == 2:
            reached.set()
        await gate.wait()
        return await real_select(bot, account, actor, guard=guard)

    p.password_tasks.select = blocked_select
    await start_scope(p, A)
    await start_scope(p, B)
    # Both runners stall before the shared account's task is ever created.
    await asyncio.wait_for(reached.wait(), 5)
    await env.close_plugin(p)
    q = await env.open_plugin()
    env.plugin = q
    assert (await q.emergency.status(BOT, group=A))['phase'] == 'interrupted'
    assert (await q.emergency.status(BOT, group=B))['phase'] == 'interrupted'
    await start_scope(q, A)
    await drain(q)
    await start_scope(q, B)
    await drain(q)
    a = await q.emergency.status(BOT, group=A)
    b = await q.emergency.status(BOT, group=B)
    shared_a = next(i for i in a['accounts'] if i['account'] == SHARED)
    shared_b = next(i for i in b['accounts'] if i['account'] == SHARED)
    assert shared_a['task'] == shared_b['task']
    assert shared_a['current_status'] == 'success' and shared_b['current_status'] == 'success'
    assert sorted(env.submissions) == sorted(LOGINS.values()) and len(env.submissions) == 3


async def test_restart_global_only_continue_verifies_original_submission(env):
    p = env.plugin
    submitted = asyncio.Event()

    async def interrupted(values, *, before_submit):
        await before_submit()
        env.submissions.append(values.phone)
        submitted.set()
        await asyncio.Event().wait()

    p.password_tasks.protocol = interrupted
    await start_scope(p, None)
    await asyncio.wait_for(submitted.wait(), 5)
    snapshot = await p.emergency.status(BOT)
    key = snapshot['accounts'][0]['task']
    await env.close_plugin(p)
    q = await env.open_plugin()
    env.plugin = q
    resumed = await q.emergency.status(BOT)
    assert resumed['phase'] == 'interrupted' and resumed['accounts'][0]['task'] == key
    assert q.password_tasks.is_paused(BOT, SHARED)
    calls = []
    verifying, verified = asyncio.Event(), asyncio.Event()

    async def verify(values):
        calls.append(values.phone)
        verifying.set()
        await verified.wait()
        return VerifyResult(True, ErrorCode.NONE)

    q.password_tasks.verifier = verify
    await start_scope(q, None)
    try:
        await asyncio.wait_for(verifying.wait(), 5)
    finally:
        verified.set()
    await drain(q)
    result = await q.emergency.status(BOT)
    assert result['accounts'][0]['task'] == key
    assert calls == [LOGINS[SHARED]]
    assert sorted(env.submissions) == sorted(LOGINS.values()) and len(env.submissions) == 3
    assert not q.emergency.current(BOT)
    assert not q.password_tasks.is_paused(BOT, SHARED)


async def test_shared_task_removed_scope_skips_but_other_scope_keeps_result(env):
    p = env.plugin
    waiting, submit = asyncio.Event(), asyncio.Event()

    async def blocked(values, *, before_submit):
        if values.phone == LOGINS[SHARED]:
            waiting.set()
            await submit.wait()
        return await env.change(values, before_submit=before_submit)

    p.password_tasks.protocol = blocked
    await start_scope(p, A)
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        await start_scope(p, B)
        account = await p.store.get(BOT, 'accounts', SHARED)
        await p.store._put_account(BOT, SHARED, {**account, 'open_groups': [B]})
    finally:
        submit.set()
    await drain(p)
    a = await p.emergency.status(BOT, group=A)
    b = await p.emergency.status(BOT, group=B)
    shared_a = next(i for i in a['accounts'] if i['account'] == SHARED)
    shared_b = next(i for i in b['accounts'] if i['account'] == SHARED)
    assert shared_a['task'] == shared_b['task']
    assert shared_a['reason'] == 'account_scope_changed'
    assert shared_b['current_status'] == 'success'
    assert sorted(env.submissions) == sorted(LOGINS.values()) and len(env.submissions) == 3


async def test_local_save_failure_allows_group_exit_and_restart_only_saves(env, monkeypatch):
    p = env.plugin

    async def fail(*_args):
        raise OSError('synthetic-local-write-error')

    monkeypatch.setattr(p.password_tasks, '_commit_local', fail)
    await p.group_emergency_action(event(), 'enter')
    await click(env)
    await drain(p)
    status = await p.emergency.status(BOT, group=A)
    task = status['accounts'][0]['task']
    assert status['accounts'][0]['current_status'] == 'reported_success'
    assert p.account_paused(BOT, SHARED, group=B)
    await p.group_emergency_action(event(), 'exit')
    await click(env)
    assert p.emergency.current(BOT, A) and p.account_paused(BOT, SHARED, group=A)
    assert '账号暂停' in env.sender.replies[-1][1]

    await env.close_plugin(p)
    q = await env.open_plugin()
    assert (await q.password_tasks.get(BOT, task))['state'] == 'completed'
    assert (await q.emergency.status(BOT, group=A))['state'] == 'exited'
    assert not q.account_paused(BOT, SHARED, group=A)
    assert env.submissions == [LOGINS[SHARED], LOGINS[A_ONLY]]
