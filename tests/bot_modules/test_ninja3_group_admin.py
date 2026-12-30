"""Group-admin authority through simulated QQ and temporary databases."""

import asyncio
import logging
from contextlib import asynccontextmanager
from itertools import product
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from account_host import account_host as account_host  # noqa: F401
from cryptography.fernet import Fernet
from test_access_control import access_host as access_host  # noqa: F401
from test_access_control import lifecycle_done, platform_member, request
from test_ninja3 import SECRET, acl_request
from test_ninja3 import ninja as ninja  # noqa: F401
from test_owner_menu import button, private_group
from test_owner_menu import menu as menu  # noqa: F401

BOT, GROUP = 'bot-a', 'group-a'
OWNER, FIRST, SECOND, MEMBER = 'owner-a', 'MEMBERA', 'MEMBERB', 'MEMBERC'


@pytest.fixture
async def configured(ninja):
    h = ninja
    h.primary = await h.setup()
    for who in (FIRST, SECOND, MEMBER, OWNER):
        await h.state.confirm_member(BOT, GROUP, who, evidence='synthetic owner verification', member_role='admin' if who == FIRST else 'member')
    await h.state.refresh(BOT, GROUP)
    return h


def owner():
    return SimpleNamespace(appid=BOT, group_id=GROUP, raw_user_id=OWNER, user_id=OWNER, is_channel=False)


def admins(host):
    return host.ninja().group_admin


async def click(h, data, *, user=OWNER, group=GROUP, bot=BOT):
    await h.click(data, user=user, group=group, bot=bot)
    return h.texts()


async def role(h, member=FIRST, *, grant=True, confirm=True):
    label = '授权管理员' if grant else '撤销管理员'
    (reply,) = await h.say(label, user=OWNER, mentions=[member])
    assert f'确认{label}' in reply
    ok = button(h, '确认')
    if confirm:
        assert ('设为本群管理员' if grant else '在本群的管理员权限') in str(await click(h, ok))
    return ok


async def toggle(h, permission, enabled):
    service = admins(h)
    switches, _ = await service.settings(owner(), GROUP)
    if switches[permission][0] != enabled:
        assert await service.set_switch(owner(), GROUP, permission, enabled, switches[permission][1], service.generation)


async def test_slash_grants_keep_native_mentions_and_confirmation(configured):
    h = configured
    assert '确认授权管理员' in str(await h.say('/授权管理员', user=OWNER, mentions=[FIRST]))
    assert '已将' in str(await click(h, button(h, '确认')))
    await toggle(h, 'member_query', True)
    assert '仅主人可用' in str(await h.say('/授权管理员', user=FIRST, mentions=[SECOND]))
    assert '请发送' in str(await h.say('/授权 额外文字', user=FIRST, mentions=[MEMBER]))
    assert '群内公开可见' in str(await h.say('/授权', user=FIRST, mentions=[MEMBER]))
    assert '已授权' in str(await h.say('/授权', user=OWNER, mentions=[SECOND]))


async def test_admin_role_lifecycle_query_independence_and_replay(configured):
    from plugins.ninja3.owner_commands import TargetStateChangedError

    h = configured
    assert await admins(h).identity(BOT, GROUP, FIRST) is None  # QQ role = admin
    assert await h.say('授权管理员', user=FIRST, mentions=[SECOND]) == ['仅主人可用']
    assert '请发送' in str(await h.say('授权管理员', user=OWNER, mentions=[FIRST, SECOND]))
    assert '请发送' in str(await h.say('授权管理员 MEMBERA', user=OWNER))
    ok = await role(h, confirm=False)
    for user, group, bot in ((FIRST, GROUP, BOT), (OWNER, 'group-b', BOT), ('owner-b', GROUP, 'bot-b')):
        assert await click(h, ok, user=user, group=group, bot=bot) == ['已失效']
    assert '设为本群管理员' in str(await click(h, ok))
    assert await click(h, ok) == ['已失效']
    assert (await h.say('账号 账号A', user=FIRST))[-1] == SECRET
    assert await h.say('授权管理员', user=OWNER, mentions=[FIRST]) == ['该成员已是本群管理员']
    stamp = await admins(h).authorize(BOT, GROUP, FIRST, 'single')
    older_revoke = await role(h, grant=False, confirm=False)
    h.lifecycle('GROUP_MEMBER_REMOVE', sequence=2, timestamp=1000, member=FIRST)
    await lifecycle_done(h, 2)
    assert not (await admins(h).record(BOT, GROUP))['members'][FIRST]['active']
    assert await admins(h).identity(BOT, GROUP, FIRST) is None
    h.lifecycle('GROUP_MEMBER_ADD', sequence=3, timestamp=1001, member=FIRST)
    await lifecycle_done(h, 3)
    await h.state.confirm_member(BOT, GROUP, FIRST, evidence='synthetic rejoin')
    assert await admins(h).identity(BOT, GROUP, FIRST) is None
    await role(h)
    assert '状态已变化' in str(await click(h, older_revoke))
    with pytest.raises(TargetStateChangedError):
        await admins(h).revalidate(stamp, bot=BOT, group=GROUP, actor=FIRST, permission='single')
    assert await admins(h).identity(BOT, 'group-b', FIRST) is None
    assert await admins(h).identity('bot-b', GROUP, FIRST) is None


async def test_all_switch_combinations_and_authorization_stamps(configured):
    from plugins.ninja3.group_admin import DEFAULTS, PERMISSIONS
    from plugins.ninja3.owner_commands import TargetStateChangedError
    from plugins.ninja3.service import BusinessError

    h = configured
    await role(h)
    await role(h, SECOND)
    service = admins(h)
    assert await service.identity(BOT, GROUP, FIRST) == DEFAULTS
    for values in product((False, True), repeat=len(PERMISSIONS)):
        expected = dict(zip(PERMISSIONS, values, strict=True))
        for permission, value in expected.items():
            await toggle(h, permission, value)
            if value:
                stamp = await service.authorize(BOT, GROUP, FIRST, permission)
                gate = await service.revalidate(stamp, bot=BOT, group=GROUP, actor=FIRST, permission=permission)
                assert gate()
                with pytest.raises(TargetStateChangedError):
                    await service.revalidate(stamp, bot=BOT, group=GROUP, actor=SECOND, permission=permission)
            else:
                with pytest.raises(BusinessError, match=f'本群暂未开启「{PERMISSIONS[permission]}」，请联系主人开启。') as denied:
                    await service.authorize(BOT, GROUP, FIRST, permission)
                assert denied.value.status == 403
        for person in (FIRST, SECOND):
            assert await service.identity(BOT, GROUP, person) == expected
    stamp = await service.authorize(BOT, GROUP, FIRST, 'single')
    await toggle(h, 'single', False)
    await toggle(h, 'single', True)
    with pytest.raises(TargetStateChangedError):
        await service.revalidate(stamp, bot=BOT, group=GROUP, actor=FIRST, permission='single')
    await role(h, FIRST, grant=False)
    await role(h, SECOND, grant=False)
    assert await h.plugins.reload('ninja3')
    assert {k: v[0] for k, v in (await admins(h).settings(owner(), GROUP))[0].items()} == dict.fromkeys(PERMISSIONS, True)
    assert await admins(h).identity(BOT, GROUP, FIRST) is None


@pytest.mark.parametrize('event_type', ['GROUP_AT_MESSAGE_CREATE', 'GROUP_MESSAGE_CREATE'])
async def test_member_permission_denials_distinguish_identity_without_exposing_settings(configured, caplog, event_type):
    h = configured
    caplog.set_level(logging.INFO, logger='ElainaBot')
    no_role = '只有主人和获得授权的管理员可以操作。'
    disabled = '本群暂未开启「成员查密授权」，请联系主人开启。'

    async def denied(reply, reason):
        for command in ('授权', '授权查密', '撤销', '撤销查密'):
            caplog.clear()
            assert await h.say(command, user=FIRST, mentions=[MEMBER], event_type=event_type) == [reply]
            audit, = [entry.getMessage() for entry in caplog.records if 'permission=member_query' in entry.getMessage()]
            assert f'permission=member_query reason={reason}' in audit
            assert all(value not in audit for value in (BOT, GROUP, FIRST, MEMBER, SECRET, 'fake-login', 'fake-message', '<@', '显示名'))
        snapshot = await h.access.access_snapshot(BOT, 'ninja3')
        assert not snapshot['grants'] and not snapshot['revocations'] and not snapshot['delegations']

    await denied(no_role, 'not_admin')
    await role(h)
    await denied(disabled, 'switch_disabled')
    assert (await h.say('账号 账号A', user=FIRST))[-1] == SECRET
    await toggle(h, 'member_query', True)
    await role(h, grant=False)
    await denied(no_role, 'not_admin')


async def test_only_recorded_admin_sees_unavailable_group_state(configured, caplog):
    h = configured
    await role(h)
    caplog.set_level(logging.INFO, logger='ElainaBot')

    async def temporarily_unavailable():
        caplog.clear()
        assert await h.say('授权', user=FIRST, mentions=[MEMBER]) == ['群状态暂不可用，请稍后重试。']
        assert 'permission=member_query reason=group_unavailable' in caplog.text
        assert 'reason=not_admin' not in caplog.text

    with h.ninja().writing(BOT):
        await temporarily_unavailable()
    h.state.recovery.invalidate(BOT, reason='test_disconnect')
    await temporarily_unavailable()
    caplog.clear()
    assert await h.say('授权查密', user=SECOND, mentions=[MEMBER]) == ['只有主人和获得授权的管理员可以操作。']
    assert 'reason=group_unavailable' not in caplog.text
    assert 'permission=member_query reason=not_admin' in caplog.text
    assert not (await h.access.access_snapshot(BOT, 'ninja3'))['grants']


async def test_old_admin_menu_identifies_the_closed_switch(configured):
    from plugins.ninja3.group_admin import PERMISSIONS

    h = configured
    await role(h)
    await toggle(h, 'member_query', True)
    for permission, label in PERMISSIONS.items():
        await h.say('管理员菜单', user=FIRST)
        old_menu = button(h, '开启本群紧急模式' if permission == 'emergency' else label)
        await toggle(h, permission, False)
        assert await click(h, old_menu, user=FIRST) == [f'「{label}」已关闭，请重新打开管理员菜单。']


async def test_closing_member_permission_invalidates_pending_grant(configured):
    h = configured
    await role(h)
    await toggle(h, 'member_query', True)
    assert '确认授权查密' in str(await h.say('授权查密', user=FIRST, mentions=[MEMBER]))
    old_confirm = button(h, '确认')
    await toggle(h, 'member_query', False)
    await h.say('管理员菜单', user=FIRST)
    assert '成员查密授权' not in {b['text'] for row in h.sender.keyboards[-1] for b in row}
    await toggle(h, 'member_query', True)
    assert await click(h, old_confirm, user=FIRST) == ['已失效']
    assert not (await h.access.access_snapshot(BOT, 'ninja3'))['grants']


async def test_delegated_query_authorization_uses_existing_sources(configured):
    h = configured
    await role(h)
    await role(h, SECOND)
    assert await h.say('授权', user=FIRST, mentions=[MEMBER]) == ['本群暂未开启「成员查密授权」，请联系主人开启。']
    await toggle(h, 'member_query', True)
    for target in (OWNER, FIRST, SECOND):
        assert '确认' not in str(await h.say('授权', user=FIRST, mentions=[target]))
    prompt = await h.say('授权', user=FIRST, mentions=[MEMBER])
    assert '群内公开可见' in str(prompt)
    ok = button(h, '确认')
    assert await click(h, ok, user=SECOND) == ['已失效']
    assert await click(h, ok, user=FIRST, group='group-b') == ['已失效']
    assert '已授权查密' in str(await click(h, ok, user=FIRST))
    assert await click(h, ok, user=FIRST) == ['已失效']
    snapshot = await h.access.access_snapshot(BOT, 'ninja3')
    assert [(g['member'], g.get('granted_by')) for g in snapshot['grants']] == [(MEMBER, FIRST)]
    await assert_existing_grant(h, SECOND, MEMBER)
    assert SECRET in str(await h.say('账号 账号A', user=MEMBER))
    await h.say('撤销', user=SECOND, mentions=[MEMBER])
    stale = button(h, '确认')
    await toggle(h, 'member_query', False)
    await toggle(h, 'member_query', True)
    assert await click(h, stale, user=SECOND) == ['已失效']
    assert SECRET in str(await h.say('账号 账号A', user=MEMBER))
    await h.say('授权', user=OWNER, mentions=[MEMBER])
    await h.say('撤销', user=SECOND, mentions=[MEMBER])
    ok = button(h, '确认')
    assert '撤销' in str(await click(h, ok, user=SECOND))
    assert SECRET not in str(await h.say('账号 账号A', user=MEMBER))
    snapshot = await h.access.access_snapshot(BOT, 'ninja3')
    assert snapshot['grants'] == []
    assert snapshot['revocations'][0]['revoked_by'] == SECOND


async def test_delegated_noops_survive_access_reload_in_owner_snapshot(configured):
    h = configured
    await role(h)
    await role(h, SECOND)
    await toggle(h, 'member_query', True)

    async def owner_snapshot():
        response = await request(h, consumer='ninja3')
        assert response.status == 200
        return (await response.json())['data']

    async def confirm(command, actor, expected):
        assert '确认' in str(await h.say(command, user=actor, mentions=[MEMBER]))
        assert expected in str(await click(h, button(h, '确认'), user=actor))

    h.access.clock = lambda: 100
    await confirm('撤销', FIRST, '没有可撤销的本群查密来源')
    empty = await owner_snapshot()
    assert empty['grants'] == empty['revocations'] == []
    await confirm('授权', FIRST, '已授权查密')
    original = await owner_snapshot()
    (source,) = original['grants']
    assert source['granted_by'] == FIRST
    decision = await h.access.evaluate(BOT, 'ninja3', 'query', GROUP, MEMBER, h.primary['id'])
    assert decision['allowed']

    h.access.clock = lambda: 200
    # The QQ entry point now answers duplicates without writing. A second
    # caller reaching the transactional API must still be idempotent and audited.
    async with h.access.member_access_write(
        BOT, 'ninja3', 'grant', function='query', group=GROUP, member=MEMBER, actor=SECOND,
        version=(decision['generation'], decision['version']),
        actor_fact=await h.state.fact(BOT, GROUP, SECOND), target_fact=await h.state.fact(BOT, GROUP, MEMBER),
    ) as commit:
        assert await commit() == {'id': source['id'], 'existing': True}
    assert h.access.decision_current(BOT, decision)
    await h.modules.disable('access_control', _persist=False)
    await h.modules.enable('access_control', _skip_deps=True, _persist=False)
    saved = await owner_snapshot()
    assert saved['grants'] == original['grants'] and saved['revocations'] == []
    removed, repeated = saved['delegations']
    assert removed['id'] != repeated['id']
    for record, outcome in (
        (removed, ('revoke', FIRST, None, 'no_source', 100)),
        (repeated, ('grant', SECOND, source['id'], 'existing', 200)),
    ):
        assert (record['function'], record['group'], record['member']) == ('query', GROUP, MEMBER)
        assert tuple(record[field] for field in ('action', 'actor', 'source', 'result', 'created_at')) == outcome
    assert (await request(h, consumer='ninja3', authenticated=False)).status == 401


async def test_revoke_receipt_distinguishes_group_invoke_from_ninja3_query(configured):
    h = configured
    await role(h)
    await toggle(h, 'member_query', True)
    status, body = await acl_request(
        h,
        {
            'operation': 'policy',
            'function': 'query',
            'policy': {'kind': 'group', 'groups': [GROUP]},
        },
    )
    assert status == 200, body
    assert (await h.access.evaluate(BOT, 'ninja3', 'query', GROUP, MEMBER, action='invoke'))['reason'] == 'group_member'
    assert '确认撤销查密' in str(await h.say('撤销', user=FIRST, mentions=[MEMBER]))
    (receipt,) = await click(h, button(h, '确认'), user=FIRST)
    assert '没有可撤销的本群查密来源' in receipt
    assert '仍保留调用资格，但本群当前无可查账号' in receipt
    assert await h.say('账号 账号A', user=MEMBER) == ['你暂无查询权限，已记录给主人']


@pytest.mark.parametrize('can_view', [False, True])
async def test_revoke_receipt_checks_account_view_after_invoke(configured, monkeypatch, can_view):
    h = configured
    await role(h)
    await toggle(h, 'member_query', True)
    await h.say('授权', user=FIRST, mentions=[MEMBER])
    assert '已授权查密' in str(await click(h, button(h, '确认'), user=FIRST))
    closed = await h.setup(group='group-b', name='另一群账号')
    surviving_resource = h.primary['id'] if can_view else closed['id']
    original_write = h.access.member_access_write

    @asynccontextmanager
    async def write_with_independent_owner_grant(*args, **kwargs):
        async with original_write(*args, **kwargs) as commit:
            yield commit
        # Schedule a real owner write after the revocation lock releases and before the receipt.
        status, body = await acl_request(
            h,
            {
                'operation': 'grant',
                'function': 'query',
                'group': GROUP,
                'member': MEMBER,
                'resources': [surviving_resource],
            },
        )
        assert status == 200, body

    monkeypatch.setattr(h.access, 'member_access_write', write_with_independent_owner_grant)
    assert '确认撤销查密' in str(await h.say('撤销', user=FIRST, mentions=[MEMBER]))
    (receipt,) = await click(h, button(h, '确认'), user=FIRST)
    assert '已撤销本群查密来源' in receipt
    assert (await h.access.evaluate(BOT, 'ninja3', 'query', GROUP, MEMBER, action='invoke'))['allowed']
    assert ('其他规则仍允许查询' in receipt) == can_view
    assert ('仍保留调用资格，但本群当前无可查账号' in receipt) == (not can_view)
    assert SECRET not in receipt
    assert (SECRET in str(await h.say('账号 账号A', user=MEMBER))) == can_view


async def test_pending_member_action_rejects_new_role_and_recovery(configured):
    h = configured
    await role(h)
    await toggle(h, 'member_query', True)
    await h.say('授权', user=FIRST, mentions=[MEMBER])
    ok = button(h, '确认')
    await role(h, MEMBER)
    assert '目标状态已变化' in str(await click(h, ok, user=FIRST))
    await h.say('授权', user=FIRST, mentions=[SECOND])
    ok = button(h, '确认')
    for who in (FIRST, SECOND, MEMBER, OWNER):
        platform_member(h, who)
    h.state.recovery.invalidate(BOT, reason='test_disconnect')
    assert await admins(h).identity(BOT, GROUP, FIRST) is None
    assert await h.state.rebuild(BOT)
    assert '目标状态已变化' in str(await click(h, ok, user=FIRST))
    assert (await h.access.access_snapshot(BOT, 'ninja3'))['grants'] == []
    assert await admins(h).identity(BOT, GROUP, FIRST)
    await h.say('授权', user=FIRST, mentions=[SECOND])
    ok = button(h, '确认')
    assert await h.plugins.reload('ninja3')
    assert await click(h, ok, user=FIRST) == ['已失效']
    assert await h.modules.reload('group_state')
    assert admins(h).source is h.state
    assert await admins(h).identity(BOT, GROUP, FIRST) is None
    assert await h.state.rebuild(BOT)
    assert await admins(h).identity(BOT, GROUP, FIRST)


@pytest.mark.parametrize('denial', ['acl', 'framework'])
async def test_revoke_denied_member_leaves_deny_and_other_group(configured, denial):
    from core.plugin._blacklist import get_blacklist_map, set_blacklist_map

    h = configured
    await role(h)
    await toggle(h, 'member_query', True)
    await h.setup(group='group-b', name='其他群账号')
    await h.say('授权', user=OWNER, mentions=[MEMBER])
    await h.say('授权', user=OWNER, group='group-b', mentions=[MEMBER])
    if denial == 'acl':
        await h.access.manage_access(BOT, 'ninja3', 'deny', function='query', group=GROUP, member=MEMBER)
    group_before = await h.access.access_snapshot(BOT, 'ninja3')
    assert {grant['group'] for grant in group_before['grants']} == {GROUP, 'group-b'}
    blacklist = get_blacklist_map(BOT, 'user')
    if denial == 'framework':
        set_blacklist_map(BOT, 'user', {**blacklist, MEMBER: 'synthetic denial'})
    try:
        reply = str(await h.say('授权', user=FIRST, mentions=[MEMBER]))
        assert '确认授权' not in reply and '已有查密授权' not in reply
        assert '确认撤销查密' in str(await h.say('撤销', user=FIRST, mentions=[MEMBER]))
        assert '已撤销本群查密来源' in str(await click(h, button(h, '确认'), user=FIRST))
        after = await h.access.access_snapshot(BOT, 'ninja3')
        assert [grant['group'] for grant in after['grants']] == ['group-b']
        assert after['denies'] == group_before['denies']
        assert (after['revocations'][-1]['group'], after['revocations'][-1]['revoked_by']) == (GROUP, FIRST)
        if denial == 'framework':
            assert MEMBER in get_blacklist_map(BOT, 'user')
    finally:
        set_blacklist_map(BOT, 'user', blacklist)
    if denial == 'acl':
        await h.access.manage_access(BOT, 'ninja3', 'allow', function='query', group=GROUP, member=MEMBER)
    assert not (await h.access.evaluate(BOT, 'ninja3', 'query', GROUP, MEMBER, action='invoke'))['allowed']
    assert (await h.access.evaluate(BOT, 'ninja3', 'query', 'group-b', MEMBER, action='invoke'))['allowed']


@pytest.mark.parametrize('change', ['emergency', 'acl_version'])
async def test_final_checks_run_after_acl_write_lock(configured, monkeypatch, change):
    from contextlib import asynccontextmanager

    h = configured
    await role(h)
    await toggle(h, 'member_query', True)
    await h.say('授权', user=FIRST, mentions=[MEMBER])
    ok = button(h, '确认')
    started = asyncio.Event()
    real_write = h.access.member_access_write
    acl_edit = None

    @asynccontextmanager
    async def write(*args, **kwargs):
        started.set()
        async with real_write(*args, **kwargs) as commit:
            yield commit

    monkeypatch.setattr(h.access, 'member_access_write', write)
    async with h.access.scope_locks[(BOT, 'ninja3')]:
        if change == 'acl_version':
            # Queue an owner denial of another member ahead of this confirmation.
            acl_edit = asyncio.create_task(h.access.manage_access(BOT, 'ninja3', 'deny', function='query', group=GROUP, member=SECOND))
            await asyncio.sleep(0)
        confirmation = asyncio.create_task(click(h, ok, user=FIRST))
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            if change == 'emergency':
                monkeypatch.setattr(h.ninja().emergency, 'current', lambda bot, group=None: False)
        except BaseException:
            confirmation.cancel()
            await asyncio.gather(confirmation, return_exceptions=True)
            if acl_edit:
                acl_edit.cancel()
                await asyncio.gather(acl_edit, return_exceptions=True)
            raise
    if acl_edit:
        await acl_edit
    assert '目标状态已变化' in str(await confirmation)
    assert (await h.access.access_snapshot(BOT, 'ninja3'))['grants'] == []


async def assert_existing_grant(h, actor, member, *, automatic=False):
    before = await h.access.access_snapshot(BOT, 'ninja3')
    cards = len(h.sender.keyboards)
    for name in ('授权', '授权查密'):
        (reply,) = await h.say(name, user=actor, mentions=[member])
        assert '已有查密授权' in reply and '确认授权' not in reply
        assert ('入群' in reply) == automatic
        assert len(h.sender.keyboards) == cards
    assert await h.access.access_snapshot(BOT, 'ninja3') == before


async def join_newcomer(h, *, automatic=False):
    await role(h)
    await toggle(h, 'member_query', True)
    if automatic:
        assert (await h.ninja_api('POST', 'groups', {'group': GROUP, 'auto_grant': True}))[0] == 200
    newcomer = 'NEWCOMER'
    h.lifecycle('GROUP_MEMBER_ADD', sequence=2, timestamp=1000, member=newcomer)
    await lifecycle_done(h, 2)
    proof = await h.state.fact(BOT, GROUP, newcomer)
    assert not proof['usable'] and h.state.join_current(proof)
    return newcomer


@pytest.mark.parametrize('lookup', [None, 'permission_denied', 'timeout'])
async def test_admin_revokes_then_restores_a_newcomer_without_confirming_membership(configured, monkeypatch, lookup):
    h = configured
    newcomer = await join_newcomer(h, automatic=True)
    if lookup:
        monkeypatch.setattr(h.state.reader, 'member', AsyncMock(return_value={'state': 'unknown', 'reason': lookup}))
        await h.state.verify_member(BOT, GROUP, newcomer)
        assert (await h.state.fact(BOT, GROUP, newcomer))['member']['reason'] == lookup
    assert SECRET in str(await h.say('账号 账号A', user=newcomer))
    await assert_existing_grant(h, FIRST, newcomer, automatic=True)
    assert '确认撤销查密' in str(await h.say('撤销', user=FIRST, mentions=[newcomer]))
    assert '已撤销本群查密来源' in str(await click(h, button(h, '确认'), user=FIRST))
    assert SECRET not in str(await h.say('账号 账号A', user=newcomer))
    snapshot = await h.access.access_snapshot(BOT, 'ninja3')
    (source,) = snapshot['revocations']
    assert (source['basis'], source['revoked_by']) == ('native_join', FIRST)
    assert '确认授权查密' in str(await h.say('授权查密', user=FIRST, mentions=[newcomer]))
    ok = button(h, '确认')
    assert '已授权查密' in str(await click(h, ok, user=FIRST))
    assert await click(h, ok, user=FIRST) == ['已失效']
    restored = await h.access.access_snapshot(BOT, 'ninja3')
    (grant,) = restored['grants']
    assert grant['id'] != source['id'] and grant['granted_by'] == FIRST
    assert grant['cycle'] == source['cycle'] and restored['revocations'] == snapshot['revocations']
    await assert_existing_grant(h, FIRST, newcomer)
    assert SECRET in str(await h.say('账号 账号A', user=newcomer))
    assert not (await h.state.fact(BOT, GROUP, newcomer))['usable']


@pytest.mark.parametrize('member', [FIRST, SECOND, MEMBER, 'NEWCOMER'])
async def test_each_membership_cycle_gets_its_own_grant_and_no_inherited_admin_role(configured, member):
    h = configured
    await role(h)
    await role(h, SECOND)
    await toggle(h, 'member_query', True)
    if member == MEMBER:
        await h.say('授权', user=FIRST, mentions=[member])
        assert '已授权查密' in str(await click(h, button(h, '确认'), user=FIRST))
    assert (await h.ninja_api('POST', 'groups', {'group': GROUP, 'auto_grant': True}))[0] == 200
    grants = set()
    for seq in range(2, 8, 2):
        h.lifecycle('GROUP_MEMBER_REMOVE', sequence=seq, timestamp=1000+seq, member=member)
        await lifecycle_done(h, seq)
        assert not await admins(h).identity(BOT, GROUP, member)
        assert not any(g['member'] == member for g in (await h.access.access_snapshot(BOT, 'ninja3'))['grants'])
        assert SECRET not in str(await h.say('账号 账号A', user=member))
        h.lifecycle('GROUP_MEMBER_ADD', sequence=seq+1, timestamp=1001+seq, member=member)
        await lifecycle_done(h, seq+1)
        assert not await admins(h).identity(BOT, GROUP, member)
        grant, = [g for g in (await h.access.access_snapshot(BOT, 'ninja3'))['grants'] if g['member'] == member]
        assert grant['basis'] == 'native_join' and grant['cycle'] not in grants
        grants.add(grant['cycle'])
        assert SECRET in str(await h.say('账号 账号A', user=member))
        assert await admins(h).identity(BOT, GROUP, SECOND if member == FIRST else FIRST)


@pytest.mark.parametrize('blocked_by', ['group', 'framework', 'none'])
async def test_rejoin_uses_current_rules_and_never_touches_another_group(configured, blocked_by):
    from core.plugin._blacklist import get_blacklist_map, set_blacklist_map

    h = configured
    await h.setup(group='group-b', name='其他群账号')
    for group in (GROUP, 'group-b'):
        await h.say('授权', user=OWNER, group=group, mentions=[MEMBER])
    assert (await h.ninja_api('POST', 'groups', {'group': GROUP, 'auto_grant': True}))[0] == 200
    before = (await h.access.access_snapshot(BOT, 'ninja3'))['grants']
    other, = [item for item in before if item['group'] == 'group-b']
    prior, = [item for item in before if item['group'] == GROUP]
    h.lifecycle('GROUP_MEMBER_REMOVE', sequence=2, timestamp=1000, member=MEMBER)
    await lifecycle_done(h, 2)
    assert (await h.access.access_snapshot(BOT, 'ninja3'))['grants'] == [other]
    blacklist = get_blacklist_map(BOT, 'user')
    if blocked_by == 'group':
        await h.access.manage_access(BOT, 'ninja3', 'deny', function='query', group=GROUP, member=MEMBER)
    elif blocked_by == 'framework':
        set_blacklist_map(BOT, 'user', {**blacklist, MEMBER: 'synthetic denial'})
    try:
        h.lifecycle('GROUP_MEMBER_ADD', sequence=3, timestamp=1001, member=MEMBER)
        await lifecycle_done(h, 3)
        after = (await h.access.access_snapshot(BOT, 'ninja3'))['grants']
        assert [item for item in after if item['group'] == 'group-b'] == [other]
        if blocked_by == 'none':
            fresh, = [item for item in after if item['group'] == GROUP]
            assert fresh['basis'] == 'native_join' and fresh['cycle'] != prior['cycle']
            assert SECRET in str(await h.say('账号 账号A', user=MEMBER))
        else:
            assert after == [other]
            assert SECRET not in str(await h.say('账号 账号A', user=MEMBER))
    finally:
        if blocked_by == 'framework':
            set_blacklist_map(BOT, 'user', blacklist)
    assert (await h.access.evaluate(BOT, 'ninja3', 'query', 'group-b', MEMBER, action='invoke'))['allowed']


async def test_verified_newcomer_keeps_one_effective_automatic_source(configured):
    h = configured
    newcomer = await join_newcomer(h, automatic=True)
    await h.state.confirm_member(BOT, GROUP, newcomer, evidence='synthetic owner verification')
    await assert_existing_grant(h, FIRST, newcomer, automatic=True)
    assert SECRET in str(await h.say('账号 账号A', user=newcomer))


@pytest.mark.parametrize('limited', ['one_account', 'expires', 'expired', 'no_invoke'])
async def test_partial_or_expiring_grants_do_not_hide_a_full_grant_offer(configured, limited):
    h = configured
    await role(h)
    await toggle(h, 'member_query', True)
    h.access.clock = lambda: 100
    scope = {'mode': 'continuous', 'resource_scope': {'kind': 'all'}}
    if limited == 'one_account':
        scope['resource_scope'] = {'kind': 'resources', 'ids': [h.primary['id']]}
    elif limited == 'no_invoke':
        scope['invoke'] = False
    else:
        scope['expires_at'] = 101 if limited == 'expires' else 99
    await h.access.manage_access(BOT, 'ninja3', 'grant', function='query', group=GROUP, member=MEMBER, **scope)
    before = await h.access.access_snapshot(BOT, 'ninja3')
    assert '确认授权查密' in str(await h.say('授权', user=FIRST, mentions=[MEMBER]))
    assert await h.access.access_snapshot(BOT, 'ninja3') == before
    assert '已授权查密' in str(await click(h, button(h, '确认'), user=FIRST))
    assert len((await h.access.access_snapshot(BOT, 'ninja3'))['grants']) == 2
    await assert_existing_grant(h, FIRST, MEMBER)


async def test_pending_join_cannot_override_a_group_policy(configured):
    h = configured
    newcomer = await join_newcomer(h, automatic=True)
    await h.access.manage_access(BOT, 'ninja3', 'policy', function='query', policy={'kind': 'group', 'groups': [GROUP]})
    before = await h.access.access_snapshot(BOT, 'ninja3')
    assert before['grants'] and not (await h.access.evaluate(BOT, 'ninja3', 'query', GROUP, newcomer, action='invoke'))['allowed']
    cards = len(h.sender.keyboards)
    (reply,) = await h.say('授权', user=FIRST, mentions=[newcomer])
    assert '已有查密授权' not in reply and '确认授权查密' not in reply
    assert len(h.sender.keyboards) == cards
    assert await h.access.access_snapshot(BOT, 'ninja3') == before


async def test_manual_newcomer_grant_requires_fresh_confirmation_each_cycle(configured):
    h = configured
    newcomer = await join_newcomer(h)
    assert not (await h.access.access_snapshot(BOT, 'ninja3'))['grants']
    assert '确认授权查密' in str(await h.say('授权', user=FIRST, mentions=[newcomer]))
    stale = button(h, '确认')
    h.lifecycle('GROUP_MEMBER_REMOVE', sequence=3, timestamp=1001, member=newcomer)
    await lifecycle_done(h, 3)
    assert '已退群' in str(await h.say('授权', user=FIRST, mentions=[newcomer]))
    h.lifecycle('GROUP_MEMBER_ADD', sequence=4, timestamp=1002, member=newcomer)
    await lifecycle_done(h, 4)
    assert '已授权查密' not in str(await click(h, stale, user=FIRST))
    assert not (await h.access.access_snapshot(BOT, 'ninja3'))['grants']
    assert SECRET not in str(await h.say('账号 账号A', user=newcomer))
    assert '确认授权查密' in str(await h.say('授权', user=FIRST, mentions=[newcomer]))
    assert '已授权查密' in str(await click(h, button(h, '确认'), user=FIRST))
    assert SECRET in str(await h.say('账号 账号A', user=newcomer))
    h.lifecycle('GROUP_MEMBER_REMOVE', sequence=5, timestamp=1003, member=newcomer)
    await lifecycle_done(h, 5)
    assert not (await h.access.access_snapshot(BOT, 'ninja3'))['grants']
    assert SECRET not in str(await h.say('账号 账号A', user=newcomer))


async def test_stale_join_basis_neither_grants_nor_reports_existing(configured):
    h = configured
    newcomer = await join_newcomer(h, automatic=True)
    before = await h.access.access_snapshot(BOT, 'ninja3')
    # Isolate loss of the native basis without disturbing the administrator's role.
    h.state.join_epochs[BOT] = h.state.join_epochs.get(BOT, 0) + 1
    assert not (await h.state.fact(BOT, GROUP, newcomer))['join']
    cards = len(h.sender.keyboards)
    (reply,) = await h.say('授权', user=FIRST, mentions=[newcomer])
    assert '请主人先确认在群' in reply and '已有查密授权' not in reply
    assert len(h.sender.keyboards) == cards
    assert await h.access.access_snapshot(BOT, 'ninja3') == before
    assert SECRET not in str(await h.say('账号 账号A', user=newcomer))


async def test_expired_join_between_offer_and_click_blocks_grant(configured):
    h = configured
    newcomer = await join_newcomer(h)
    assert '确认授权查密' in str(await h.say('授权查密', user=FIRST, mentions=[newcomer]))
    ok = button(h, '确认')
    h.state.join_epochs[BOT] = h.state.join_epochs.get(BOT, 0) + 1
    assert '已授权查密' not in str(await click(h, ok, user=FIRST))
    assert not (await h.access.access_snapshot(BOT, 'ninja3'))['grants']


async def test_account_scope_plans_and_independent_emergency(configured):
    from plugins.ninja3.owner_commands import TargetStateChangedError
    from plugins.ninja3.service import BusinessError

    h = configured
    await role(h)
    shared = await h.setup(name='共享账号')
    other = await h.setup(name='另一群账号', group='group-b')
    await h.setup(name='另一机器人账号', bot='bot-b')
    assert (await h.ninja_api('PATCH', 'accounts/' + shared['id'], {'open_groups': [GROUP, 'group-b']}))[0] == 200
    disabled = await h.setup(name='停用账号')
    assert (await h.ninja_api('PATCH', 'accounts/' + disabled['id'], {'enabled': False}))[0] == 200
    service = admins(h)
    plan = await service.plan(BOT, GROUP, FIRST, 'batch')
    assert {a.id for a in plan.targets} == {h.primary['id'], shared['id']}
    assert plan.shared_count == 1
    for account in (other, disabled):
        with pytest.raises(BusinessError):
            await service.plan(BOT, GROUP, FIRST, 'single', ids=[account['id']])
    await toggle(h, 'single', False)
    with pytest.raises(BusinessError):
        await service.plan(BOT, GROUP, FIRST, 'batch', ids=[shared['id']])
    await toggle(h, 'batch', False)
    plan = await service.plan(BOT, GROUP, FIRST, 'emergency')
    assert len(plan.targets) == 2 and plan.shared_count == 1
    assert (await h.ninja_api('PATCH', 'accounts/' + shared['id'], {'enabled': False}))[0] == 200
    args = dict(bot=BOT, group=GROUP, actor=FIRST, permission='emergency')
    with pytest.raises(TargetStateChangedError):
        await service.revalidate_plan(plan, **args)
    assert (await service.revalidate_plan(plan, item=h.primary['id'], **args))()
    with pytest.raises(BusinessError):
        await service.revalidate_plan(plan, item=shared['id'], **args)
    await role(h, grant=False)
    with pytest.raises(BusinessError):
        await service.revalidate_plan(plan, item=h.primary['id'], **args)


@pytest.mark.parametrize('field, temporary', [('enabled', False), ('open_groups', []), ('login', 'synthetic-other-login')])
async def test_account_plan_cannot_revive_after_legacy_account_edit(configured, field, temporary):
    from plugins.ninja3.owner_commands import TargetStateChangedError

    h = configured
    await role(h)
    key = h.primary['id']
    store = h.ninja().store
    account = await store.get(BOT, 'accounts', key)
    account.pop('scope_version')
    await store.put(BOT, 'accounts', key, account)
    service = admins(h)
    args = dict(bot=BOT, group=GROUP, actor=FIRST, permission='single')
    old = await service.plan(**args, ids=[key])
    assert old.targets[0].scope_version is None

    for value in (temporary, account[field]):
        assert (await h.ninja_api('PATCH', 'accounts/' + key, {field: value}))[0] == 200

    fresh = await service.plan(**args, ids=[key])
    assert (await service.revalidate_plan(fresh, **args))()
    with pytest.raises(TargetStateChangedError):
        await service.revalidate_plan(old, **args)


async def test_account_plan_cannot_revive_after_same_cycle_fact_refresh(configured):
    from plugins.ninja3.owner_commands import TargetStateChangedError

    h = configured
    await role(h)
    service = admins(h)
    args = dict(bot=BOT, group=GROUP, actor=FIRST, permission='single')
    old = await service.plan(**args, ids=[h.primary['id']])
    before = await h.state.fact(BOT, GROUP, FIRST)
    entered, release = asyncio.Event(), asyncio.Event()
    old_reader = h.sender.get_group_bot_state

    async def delayed(*args, **kwargs):
        entered.set()
        await release.wait()
        return await old_reader(*args, **kwargs)

    h.sender.get_group_bot_state = delayed
    refresh = asyncio.create_task(h.state.refresh(BOT, GROUP))
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        assert await service.identity(BOT, GROUP, FIRST) is None
    finally:
        release.set()
        await refresh
    after = await h.state.fact(BOT, GROUP, FIRST)
    assert before['member']['cycle'] == after['member']['cycle']
    assert before['recovery_revision'] == after['recovery_revision']
    assert (await service.revalidate_plan(await service.plan(**args, ids=[h.primary['id']]), **args))()
    with pytest.raises(TargetStateChangedError):
        await service.revalidate_plan(old, **args)


@pytest.mark.parametrize('exit_actor', [FIRST, OWNER])
@pytest.mark.parametrize('close_group', [False, True])
async def test_admin_emergency_dispatch_and_confirmed_exit_after_group_loses_scope(configured, exit_actor, close_group):
    h = configured
    p = h.ninja()
    await role(h)
    await toggle(h, 'emergency', False)
    assert await h.say('忍3本群紧急模式', user=FIRST) == ['本群暂未开启「本群紧急模式」，请联系主人开启。']
    assert (await p.emergency.status(BOT, group=GROUP))['state'] == 'inactive'
    await toggle(h, 'emergency', True)
    assert await h.say('忍3本群紧急模式', user=MEMBER) == []

    assert '本群会暂停查密' in str(await h.say('忍3本群紧急模式', user=FIRST))
    start = button(h, '确认开启')
    for user, group, bot in ((SECOND, GROUP, BOT), (FIRST, 'group-b', BOT), (FIRST, GROUP, 'bot-b')):
        assert await click(h, start, user=user, group=group, bot=bot) == ['已失效']
    assert p.emergency.current(BOT, GROUP)
    assert '已开启' in str(await click(h, start, user=FIRST))
    await asyncio.gather(*p.emergency.runners.values())
    assert not p.emergency.active(BOT) and not p.emergency.current(BOT, GROUP)
    assert p.emergency.current(BOT, 'group-b') and p.emergency.current('bot-b', GROUP)
    assert '已开启' in str(await h.say('忍3本群紧急状态', user=FIRST))
    assert await click(h, start, user=FIRST) == ['已失效']

    if close_group:
        assert (await h.ninja_api('POST', 'groups', {'group': GROUP, 'enabled': False}))[0] == 200
    else:
        assert (await h.ninja_api('PATCH', f'accounts/{h.primary["id"]}', {'open_groups': []}))[0] == 200
    await h.say('忍3退出本群紧急模式', user=exit_actor)
    assert '已取消' in str(await click(h, button(h, '取消'), user=exit_actor))
    assert not p.emergency.current(BOT, GROUP)
    await h.say('忍3退出本群紧急模式', user=exit_actor)
    assert '已退出' in str(await click(h, button(h, '确认退出'), user=exit_actor))
    assert p.emergency.current(BOT, GROUP)
    assert (await p.store.get(BOT, 'groups', GROUP))['enabled'] is (not close_group)


async def test_admin_emergency_revocation_stops_pending_submit_and_allows_takeover(configured, tmp_path):
    from plugins.ninja3.password_protocol import ChangeResult, ErrorCode, RemoteStatus, Stage

    h = configured
    p = h.ninja()
    await role(h)
    await role(h, SECOND)
    key = tmp_path / 'emergency-intents.key'
    key.write_bytes(Fernet.generate_key())
    key.chmod(0o600)
    p.password_tasks.cipher = type(p.password_tasks.cipher)(str(key))
    ready, release = asyncio.Event(), asyncio.Event()
    submissions = []

    async def change(values, *, before_submit):
        ready.set()
        await release.wait()
        await before_submit()
        submissions.append(values.phone)
        return ChangeResult(Stage.SUBMIT, RemoteStatus.REPORTED_SUCCESS, ErrorCode.NONE)

    p.password_tasks.protocol = change
    await h.say('忍3本群紧急模式', user=FIRST)
    await click(h, button(h, '确认开启'), user=FIRST)
    try:
        await asyncio.wait_for(ready.wait(), timeout=5)
        await role(h, grant=False)
        await role(h)
    finally:
        release.set()
        await asyncio.gather(*p.emergency.runners.values())
    interrupted = await p.emergency.status(BOT, group=GROUP)
    assert (interrupted['phase'], interrupted['error'], submissions) == ('interrupted', 'authority_lost', [])
    assert not p.emergency.current(BOT, GROUP)

    await h.say('忍3本群紧急模式', user=SECOND)
    await click(h, button(h, '确认继续'), user=SECOND)
    await asyncio.gather(*p.emergency.runners.values())
    assert len(submissions) == 1
    assert (await p.emergency.status(BOT, group=GROUP))['phase'] == 'complete'
    assert not p.emergency.current(BOT, GROUP)


@pytest.mark.parametrize('change', ['regrant', 'switch', 'same-cycle'])
async def test_admin_emergency_cards_do_not_revive(configured, change):
    h = configured
    p = h.ninja()
    await role(h)
    await h.say('菜单', user=FIRST)
    menu = button(h, '开启本群紧急模式')
    await h.say('忍3本群紧急模式', user=FIRST)
    old = button(h, '确认开启')

    if change == 'regrant':
        await role(h, grant=False)
        await role(h)
    elif change == 'switch':
        await toggle(h, 'emergency', False)
        await toggle(h, 'emergency', True)
    else:
        before = await h.state.fact(BOT, GROUP, FIRST)
        await h.state.refresh(BOT, GROUP)
        after = await h.state.fact(BOT, GROUP, FIRST)
        assert after['member']['cycle'] == before['member']['cycle']
        assert after['version'] != before['version']

    assert (await admins(h).identity(BOT, GROUP, FIRST))['emergency']
    assert await click(h, old, user=FIRST) == ['已失效']
    count = len(h.sender.keyboards)
    assert await click(h, menu, user=FIRST) == ['菜单已失效，再发一次“管理员菜单”吧。']
    assert len(h.sender.keyboards) == count
    assert p.emergency.current(BOT, GROUP)
    await h.say('菜单', user=FIRST)
    assert '本群会暂停查密' in str(await click(h, button(h, '开启本群紧急模式'), user=FIRST))
    assert '已开启' in str(await click(h, button(h, '确认开启'), user=FIRST))
    await asyncio.gather(*p.emergency.runners.values())
    assert not p.emergency.current(BOT, GROUP)


async def test_single_target_batch_keeps_both_switch_versions(configured):
    from plugins.ninja3.owner_commands import TargetStateChangedError
    from plugins.ninja3.service import BusinessError

    h = configured
    await role(h)
    service = admins(h)
    args = dict(bot=BOT, group=GROUP, actor=FIRST, permission='batch')
    await toggle(h, 'batch', False)
    with pytest.raises(BusinessError, match='暂未开启「批量改密」'):
        await service.plan(**args)
    await toggle(h, 'batch', True)
    for switch in ('batch', 'single'):
        old = await service.plan(**args)
        assert old.authority.permission == 'batch' and old.all_accounts
        assert (await service.revalidate_plan(old, **args))()
        await toggle(h, switch, False)
        label = '批量改密' if switch == 'batch' else '单账号改密'
        with pytest.raises(BusinessError, match=f'暂未开启「{label}」'):
            await service.revalidate_plan(old, **args, item=h.primary['id'])
        await toggle(h, switch, True)
        with pytest.raises(TargetStateChangedError):
            await service.revalidate_plan(old, **args)


@pytest.mark.parametrize('channel', [GROUP, ''])
async def test_owner_switch_page_and_list_revoke(menu, channel, monkeypatch):
    h = menu
    await h.setup()
    await h.state.confirm_member(BOT, GROUP, FIRST, evidence='synthetic owner verification')
    await h.state.confirm_member(BOT, GROUP, OWNER, evidence='synthetic owner verification')
    await h.state.refresh(BOT, GROUP)
    await role(h)
    private_cards = []

    async def send(address, content, *, buttons, send_check):
        assert send_check()
        private_cards.append((address, content, buttons))
        return True, {'id': 'synthetic-list-reply'}, {}

    monkeypatch.setattr(h.sender, 'send_to_user', send)
    if channel:
        await h.event('主人菜单', user=OWNER)
        h.texts()
        await h.say('主人菜单', user=OWNER)
    else:
        await private_group(h)
    await click(h, button(h, '授权管理'), group=channel)
    assert [[b['text'] for b in row] for row in h.sender.keyboards[-1]] == [
        ['成员列表', '授权列表'], ['拉黑列表', '未授权查询通知'], ['管理员列表', '管理员权限'], ['返回'],
    ]
    await click(h, button(h, '管理员权限'), group=channel)
    assert [len(row) for row in h.sender.keyboards[-1]] == [2, 2, 1, 1]
    close = button(h, '关闭单账号改密')
    batch = button(h, '关闭批量改密')
    assert '单账号改密：关闭' in str(await click(h, close, group=channel))
    assert '状态已变化' in str(await click(h, close, group=channel))
    assert '批量改密：关闭' in str(await click(h, batch, group=channel))
    await click(h, button(h, '返回'), group=channel)
    replies = await click(h, button(h, '管理员列表'), group=channel)
    if channel:
        assert replies == ['已私聊发送']
        address, title, keyboard = private_cards[0]
        assert address == OWNER and '…up-a' in title and '管理员列表' in title
    else:
        keyboard = h.sender.keyboards[-1]
    revoke = next(b['data'] for row in keyboard for b in row if b['text'].startswith('撤销 '))
    if channel:
        assert '不匹配' in str(await click(h, revoke, group=channel))
        assert '仅主人可用' in str(await click(h, revoke, user=FIRST, group=''))
    assert '确认撤销管理员' in str(await click(h, revoke, group=''))
    assert '已撤销' in str(await click(h, button(h, '确认'), group=''))
    assert await admins(h).identity(BOT, GROUP, FIRST) is None


@pytest.mark.parametrize('granting', [False, True])
async def test_owner_admin_pagination_keeps_controls_on_one_row(menu, monkeypatch, granting):
    h = menu
    await h.setup()
    await h.state.refresh(BOT, GROUP)

    async def role_list(event, group, *, granting):
        return [(f'member-{i}', None, None) for i in range(9)], lambda: True

    monkeypatch.setattr(admins(h), 'role_list', role_list)
    await private_group(h)
    await click(h, button(h, '授权管理'), group='')
    await click(h, button(h, '管理员列表'), group='')
    if granting:
        await click(h, button(h, '授权管理员'), group='')
    controls = ['返回'] if granting else ['授权管理员', '返回']
    for page, arrows in enumerate([['下一页'], ['上一页', '下一页'], ['上一页']]):
        if page:
            await click(h, button(h, '下一页'), group='')
        rows = h.sender.keyboards[-1]
        assert len(rows) == (5 if page < 2 else 2)
        assert [b['text'] for b in rows[-1]] == arrows + controls
        assert all(1 <= len(row) <= 5 for row in rows)
    await click(h, button(h, '上一页'), group='')
    assert len(h.sender.keyboards[-1]) == 5
    await click(h, button(h, '返回'), group='')
    assert button(h, '授权管理员' if granting else '管理员权限')


async def test_owner_candidate_cards_stay_private_and_require_fresh_facts(menu, monkeypatch):
    h = menu
    await h.setup()
    await h.state.confirm_member(BOT, GROUP, FIRST, evidence='synthetic owner verification')
    await h.state.confirm_member(BOT, GROUP, OWNER, evidence='synthetic owner verification')
    await h.state.refresh(BOT, GROUP)
    private_cards = []

    async def send(address, content, *, buttons, send_check):
        assert send_check()
        private_cards.append((address, content, buttons))
        return True, {'id': 'synthetic-list-reply'}, {}

    monkeypatch.setattr(h.sender, 'send_to_user', send)
    await h.say('主人菜单', user=OWNER)
    await click(h, button(h, '授权管理'))
    show_list = button(h, '管理员列表')
    before = len(h.sender.keyboards)
    assert await click(h, show_list) == ['共 0 人；私聊不可用，请私聊打开主人菜单']
    assert not private_cards and len(h.sender.keyboards) == before
    await h.event('主人菜单', user=OWNER)
    h.texts()
    assert await click(h, show_list) == ['已私聊发送']
    _, _, list_buttons = private_cards.pop()
    add = next(b['data'] for row in list_buttons for b in row if b['text'] == '授权管理员')
    assert '不匹配' in str(await click(h, add))
    assert '选择授权成员' in str(await click(h, add, group=''))
    grant = next(b['data'] for row in h.sender.keyboards[-1] for b in row if b['text'].startswith('授权 '))
    await h.state.refresh(BOT, GROUP)
    assert '管理员名单已变化' in str(await click(h, grant, group=''))
    await click(h, add, group='')
    grant = next(b['data'] for row in h.sender.keyboards[-1] for b in row if b['text'].startswith('授权 '))
    assert '确认授权管理员' in str(await click(h, grant, group=''))
    assert '已将' in str(await click(h, button(h, '确认'), group=''))
    assert await admins(h).identity(BOT, GROUP, FIRST)
    h.sender.send_to_user = AsyncMock(return_value=(False, {'code': 400}, {}))
    before = len(h.sender.keyboards)
    assert await click(h, show_list) == ['共 1 人；私聊不可用，请私聊打开主人菜单']
    assert len(h.sender.keyboards) == before


async def test_admin_query_cards_only_list_visible_accounts_and_return_to_menu(configured):
    from plugins.ninja3.group_admin import PERMISSIONS

    h = configured
    await role(h)
    await h.setup(name='另一个本群账号')
    await h.setup(group='group-b', name='其他群账号')
    assert (await h.ninja_api('PATCH', f'accounts/{h.primary["id"]}', {'open_groups': [GROUP, 'group-b']}))[0] == 200
    for permission in PERMISSIONS:
        await toggle(h, permission, False)
    assert not (await h.access.access_snapshot(BOT, 'ninja3'))['grants']
    assert (await h.say('账号A', user=FIRST))[-2:] == ['fake-login', SECRET]
    assert SECRET not in str(await h.say('账号A', user=FIRST, group='group-b'))
    await h.say('', user=FIRST)
    assert [[b['text'] for b in row] for row in h.sender.keyboards[-1]] == [['账号列表', '账号详情']]
    for step in ('账号列表', '账号详情'):
        directory = await click(h, button(h, step), user=FIRST)
        assert '账号A' not in str(directory) and '其他群账号' not in str(directory)
        assert [b['text'] for row in h.sender.keyboards[-1] for b in row] == ['账号A', '另一个本群账号', '返回']
        assert ('账号和密码会发到群里' in str(directory)) == (step == '账号列表')
        assert all(b['list'] == [FIRST] for row in h.sender.keyboards[-1] for b in row)
        action = button(h, '账号A')
        assert '已失效' in str(await click(h, action, user=SECOND))
        assert '已失效' in str(await click(h, action, user=FIRST, group='group-b'))
        if step == '账号详情':
            card, = await click(h, action, user=FIRST)
            assert '账号A · 多群共用' in card and 'fake-login' not in card and SECRET not in card
            assert '账号和密码会发到群里' in card and 'group-b' not in card
            assert [[b['text'] for b in row] for row in h.sender.keyboards[-1]] == [['查看账密', '返回']]
            action = button(h, '查看账密')
            assert '选一个账号查看详情' in str(await click(h, button(h, '返回'), user=FIRST))
        assert (await click(h, action, user=FIRST))[-2:] == ['fake-login', SECRET]
        assert '管理员菜单' in str(await click(h, button(h, '返回'), user=FIRST))
    assert '账号A · 多群共用' in str(await h.say('账号详情 账号A', user=FIRST))
    assert SECRET not in str(await h.say('账号详情 其他群账号', user=FIRST))
    assert not (await h.access.access_snapshot(BOT, 'ninja3'))['grants']


async def test_admin_query_details_pagination_and_revoked_cards(configured):
    h = configured
    status, body = await acl_request(
        h, {'operation': 'grant', 'function': 'query', 'group': GROUP, 'member': FIRST, 'resources': [h.primary['id']]}
    )
    assert status == 200, body
    await role(h)
    for i in range(6):
        await h.setup(name=f'附加账号{i}')
    await h.say('忍3', user=FIRST)
    assert [b['text'] for b in h.sender.keyboards[-1][0]] == ['账号列表', '账号详情']
    await click(h, button(h, '账号详情'), user=FIRST)
    assert '2/2' in str(await click(h, button(h, '下一页'), user=FIRST))
    select = button(h, '附加账号5')
    await click(h, select, user=FIRST)
    view = button(h, '查看账密')
    assert '2/2' in str(await click(h, button(h, '返回'), user=FIRST))
    await h.say('账号列表', user=FIRST)
    text_list = button(h, '账号A')
    await role(h, grant=False)
    assert (await h.say('账号A', user=FIRST))[-1] == SECRET
    assert SECRET not in str(await click(h, text_list, user=FIRST))
    assert SECRET not in str(await h.say('附加账号5', user=FIRST))
    assert '附加账号5' not in str(await click(h, select, user=FIRST))
    assert SECRET not in str(await click(h, view, user=FIRST))
    await role(h)
    assert SECRET not in str(await click(h, text_list, user=FIRST))


async def test_admin_query_ignores_expired_join_basis_without_writing_sources(configured):
    from test_ninja3_join import Frames, auto, autos, new_session, owner_rebuild, settle

    h = configured
    frames = Frames(h)
    member = 'MEMBERJ'
    await auto(h)
    await settle(h, frames.feed('GROUP_MEMBER_ADD', member))
    (source,) = await autos(h)
    await new_session(h, frames)
    await owner_rebuild(h, FIRST, SECOND, MEMBER, OWNER, member)
    assert (await h.state.fact(BOT, GROUP, member))['join'] is None
    assert SECRET not in str(await h.say('账号A', user=member))
    await role(h, member)
    assert (await h.say('账号A', user=member))[-1] == SECRET
    assert '管理员身份' in str(await h.say('为什么', user=OWNER, mentions=[member]))
    assert await autos(h) == [source]
    await role(h, member, grant=False)
    assert SECRET not in str(await h.say('账号A', user=member))


async def test_text_directory_retries_if_admin_is_replaced_during_card_setup(configured, monkeypatch):
    h = configured
    await role(h)
    original_gate = h.ninja().admin_menu.gate

    async def replace_authority(event, stamp):
        await role(h, grant=False)
        await role(h)
        return await original_gate(event, stamp)

    monkeypatch.setattr(h.ninja().admin_menu, 'gate', replace_authority)
    assert '授权刚刚变化' in str(await h.say('账号列表', user=FIRST))


@pytest.mark.parametrize('change', ['admin', 'deny', 'emergency', 'during_send'])
async def test_admin_query_rechecks_access_before_delivery(configured, monkeypatch, change):
    h = configured
    await role(h)
    await h.say('', user=FIRST)
    await click(h, button(h, '账号列表'), user=FIRST)
    view = button(h, '账号A')
    if change == 'admin':
        await role(h, grant=False)
        assert SECRET not in str(await click(h, view, user=FIRST))
    elif change == 'emergency':
        await h.say('忍3本群紧急模式', user=FIRST)
        await click(h, button(h, '确认开启'), user=FIRST)
        await asyncio.gather(*h.ninja().emergency.runners.values())
        assert '账号列表' not in str(await h.say('忍3', user=FIRST))
        assert '查询暂停' in str(await click(h, view, user=FIRST))
    elif change == 'deny':
        await h.access.manage_access(BOT, 'ninja3', 'deny', function='query', group=GROUP, member=FIRST)
        assert SECRET not in str(await click(h, view, user=FIRST))
        assert SECRET not in str(await h.say('账号A', user=FIRST))
    else:
        revoke_role = await role(h, grant=False, confirm=False)
        original = h.ninja().rotation.prepare_delivery

        async def revoke(*args):
            token = await original(*args)
            await click(h, revoke_role)
            return token

        monkeypatch.setattr(h.ninja().rotation, 'prepare_delivery', revoke)
        result = await h.say('账号A', user=FIRST)
        assert '授权刚刚变化' in str(result) and SECRET not in str(result)


async def test_dedicated_admin_menu_matches_every_switch_combination(configured):
    from plugins.ninja3.group_admin import PERMISSIONS

    h = configured
    await h.setup(group='group-b', name='乙群别名')
    assert '管理员菜单' not in str(await h.say('', user=FIRST))
    await role(h)
    for command in ('', '管理员菜单', '菜单', '忍3'):
        assert '忍3 · 管理员菜单' in (await h.say(command, user=FIRST))[0]
    assert '管理员菜单' not in str(await h.say('', user=FIRST, group='group-b'))
    assert '管理员菜单' not in str(await h.say('', user=FIRST, at_bot=False))
    labels = PERMISSIONS | {'emergency': '开启本群紧急模式'}
    for flags in product((False, True), repeat=len(PERMISSIONS)):
        rows = [['账号列表', '账号详情']]
        for permission, enabled in zip(PERMISSIONS, flags, strict=True):
            await toggle(h, permission, enabled)
        for permissions in (('single', 'batch'), ('sync', 'member_query'), ('emergency',)):
            row = [labels[key] for key in permissions if flags[list(PERMISSIONS).index(key)]]
            if row:
                rows.append(row)
        reply = (await h.say('', user=FIRST))[0]
        assert reply == '忍3 · 管理员菜单'
        assert [[b['text'] for b in row] for row in h.sender.keyboards[-1]] == rows


@pytest.mark.parametrize('event_type', ['GROUP_AT_MESSAGE_CREATE', 'GROUP_MESSAGE_CREATE'])
async def test_real_mentions_prioritize_owner_shortcut(menu, event_type):
    from test_ninja3 import grant

    await menu.setup()
    for command, title in (
        ('', '忍3 · 主人快捷菜单'), ('菜单', '忍3 · 主人快捷菜单'),
        ('忍3', '忍3管理'), ('管理员菜单', '未知群（…up-a） · 群设置'), ('主人菜单', '主人菜单'),
    ):
        first, = await menu.say(command, user=OWNER, event_type=event_type)
        assert first.startswith(title)
        if command == '菜单':
            labels = {b['text'] for row in menu.sender.keyboards[-1] for b in row}
            assert '开启本群紧急模式' in labels
            assert '紧急模式' not in labels
    await menu.state.confirm_member(BOT, GROUP, FIRST, evidence='synthetic admin', member_role='admin')
    await menu.state.refresh(BOT, GROUP)
    assert not await menu.say('忍3', user=FIRST, event_type=event_type)
    await grant(menu, FIRST)
    for command in ('', '菜单', '忍3'):
        first, = await menu.say(command, user=FIRST, event_type=event_type)
        assert first.startswith('忍3 · 查密')
        assert [[b['text'] for b in row] for row in menu.sender.keyboards[-1]] == [['账号列表']]
    assert not await menu.say('管理员菜单', user=FIRST, event_type=event_type)
    await role(menu)
    for command in ('', '菜单', '忍3', '管理员菜单'):
        first, = await menu.say(command, user=FIRST, event_type=event_type)
        assert first.startswith('忍3 · 管理员菜单')


@pytest.mark.parametrize('event_type', ['GROUP_AT_MESSAGE_CREATE', 'GROUP_MESSAGE_CREATE'])
async def test_fixed_shortcuts_win_for_admin_with_query_permission(configured, event_type):
    from test_ninja3 import grant

    h = configured
    await role(h)
    await grant(h, FIRST)
    await h.setup(name='账号详情 账号A')
    await h.setup(name='改密 账号A')
    await h.setup(name='同步密码 账号A')
    for command in ('账号详情 账号A', '改密 账号A', '同步密码 账号A'):
        answer = await h.say(command, user=FIRST, event_type=event_type)
        assert SECRET not in str(answer)
        assert (await h.say('账号 ' + command, user=FIRST, event_type=event_type))[-1] == SECRET
    await toggle(h, 'single', False)
    assert await h.say('改密 账号A', user=FIRST, event_type=event_type) == ['本群暂未开启「单账号改密」，请联系主人开启。']


@pytest.mark.parametrize('command', ['授权', '授权查密'])
async def test_admin_member_action_from_full_group_message(configured, command):
    h = configured
    await role(h)
    await toggle(h, 'member_query', True)
    await h.say('', user=FIRST)
    await click(h, button(h, '成员查密授权'), user=FIRST)
    assert '目标成员' in str(await click(h, button(h, '授权查密'), user=FIRST))
    reply = await h.say(command, user=FIRST, mentions=[MEMBER], event_type='GROUP_MESSAGE_CREATE')
    assert '确认授权查密' in str(reply)
    answer = await click(h, button(h, '确认'), user=FIRST)
    assert '已授权' in str(answer)
    if command == '授权查密':
        assert '忍3 · 管理员菜单' in str(answer)


async def test_admin_single_final_gate_and_batch_fixed_scope(configured, tmp_path):
    from plugins.ninja3.password_protocol import ChangeResult, ErrorCode, RemoteStatus, Stage

    h = configured
    p = h.ninja()
    await role(h)
    await role(h, SECOND)
    local = await h.setup(name='账号B')
    await h.setup(group='group-b', name='乙群别名')
    key = tmp_path / 'admin-intents.key'
    key.write_bytes(Fernet.generate_key())
    key.chmod(0o600)
    p.password_tasks.cipher = type(p.password_tasks.cipher)(str(key))
    ready, release = asyncio.Event(), asyncio.Event()
    submissions = []

    async def change(values, *, before_submit):
        ready.set()
        await release.wait()
        await before_submit()
        submissions.append(values.phone)
        return ChangeResult(Stage.SUBMIT, RemoteStatus.REPORTED_SUCCESS, ErrorCode.NONE)

    p.password_tasks.protocol = change
    await h.say('', user=FIRST)
    single = button(h, '单账号改密')
    assert '失效' in str(await click(h, single, user=SECOND))
    assert '乙群别名' not in str(await click(h, single, user=FIRST))
    await click(h, button(h, '账号A'), user=FIRST)
    confirm = button(h, '确认')
    assert '失效' in str(await click(h, confirm, user=SECOND))
    assert not submissions
    response = await click(h, confirm, user=FIRST)
    assert '正在改密' in str(response)
    assert SECRET not in str(response)
    try:
        await asyncio.wait_for(ready.wait(), timeout=5)
        await toggle(h, 'single', False)
    finally:
        release.set()
        await asyncio.gather(*p.password_tasks.workers.values())
    assert not submissions
    assert '失效' in str(await click(h, confirm, user=FIRST))

    await h.say('', user=FIRST)
    await click(h, button(h, '批量改密'), user=FIRST)
    response = await click(h, button(h, '本群全部'), user=FIRST)
    assert all(name in str(response) for name in ('账号A', '账号B'))
    assert '乙群别名' not in str(response)
    await click(h, button(h, '确认'), user=FIRST)
    await asyncio.gather(*p.password_batches.runners.values())
    batches = await p.password_batches.list(BOT)
    assert len(submissions) == 2
    assert len(batches) == 1
    assert {item['account'] for item in batches[0]['items']} == {h.primary['id'], local['id']}


@pytest.mark.parametrize('close_group', [False, True])
async def test_legacy_admin_writes_stop_when_group_loses_scope(configured, close_group):
    h = configured
    await role(h)
    await toggle(h, 'member_query', True)
    await h.say('', user=FIRST)
    await click(h, button(h, '成员查密授权'), user=FIRST)
    submenu = button(h, '撤销查密')
    await h.say('授权', user=OWNER, mentions=[MEMBER])
    assert '确认撤销查密' in str(await h.say('撤销', user=FIRST, mentions=[MEMBER]))
    revoke = button(h, '确认')
    assert '本群会暂停查密' in str(await h.say('忍3本群紧急模式', user=FIRST))
    start = button(h, '确认开启')
    if close_group:
        assert (await h.ninja_api('POST', 'groups', {'group': GROUP, 'enabled': False}))[0] == 200
    else:
        assert (await h.ninja_api('PATCH', f'accounts/{h.primary["id"]}', {'open_groups': []}))[0] == 200

    assert '目标成员' not in str(await click(h, submenu, user=FIRST))
    assert '已撤销' not in str(await click(h, revoke, user=FIRST))
    assert '已开启' not in str(await click(h, start, user=FIRST))
    assert '确认撤销' not in str(await h.say('撤销', user=FIRST, mentions=[MEMBER]))
    assert '确认授权' not in str(await h.say('授权', user=FIRST, mentions=[MEMBER]))
    assert '本群会暂停查密' not in str(await h.say('忍3本群紧急模式', user=FIRST))
    assert (await h.ninja().emergency.status(BOT, group=GROUP))['state'] == 'inactive'
    assert len((await h.access.access_snapshot(BOT, 'ninja3'))['grants']) == 1


async def test_legacy_admin_emergency_checks_scope_at_write(configured, monkeypatch):
    h = configured
    await role(h)
    emergency = h.ninja().emergency
    original_enter = emergency.enter

    async def clear_accounts_before_entry(*args, **kwargs):
        assert (await h.ninja_api('PATCH', f'accounts/{h.primary["id"]}', {'enabled': False}))[0] == 200
        return await original_enter(*args, **kwargs)

    monkeypatch.setattr(emergency, 'enter', clear_accounts_before_entry)
    await h.say('忍3本群紧急模式', user=FIRST)
    assert '本群暂无开放账号' in str(await click(h, button(h, '确认开启'), user=FIRST))
    assert (await emergency.status(BOT, group=GROUP))['state'] == 'inactive'


@pytest.mark.parametrize('change', ['group', 'account'])
async def test_admin_emergency_cards_cannot_revive_after_reopening_scope(configured, change):
    h = configured
    p = h.ninja()
    await role(h)
    await h.say('忍3本群紧急模式', user=FIRST)
    old = button(h, '确认开启')
    for enabled in (False, True):
        if change == 'group':
            result = await h.ninja_api('POST', 'groups', {'group': GROUP, 'enabled': enabled})
        else:
            result = await h.ninja_api('PATCH', f'accounts/{h.primary["id"]}', {'enabled': enabled})
        assert result[0] == 200
    await click(h, old, user=FIRST)
    assert p.emergency.current(BOT, GROUP)
    fresh = button(h, '确认开启')
    assert fresh != old
    assert '已开启' in str(await click(h, fresh, user=FIRST))
    await asyncio.gather(*p.emergency.runners.values())
    assert not p.emergency.current(BOT, GROUP)
