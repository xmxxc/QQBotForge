"""Real QQ message parsing and dispatch with synthetic Ninja3 accounts."""

import pytest
from account_host import account_host as account_host  # noqa: F401
from test_access_control import access_host as access_host  # noqa: F401
from test_ninja3 import SECRET, grant
from test_ninja3 import ninja as ninja  # noqa: F401


@pytest.mark.parametrize('event_type', ['GROUP_AT_MESSAGE_CREATE', 'GROUP_MESSAGE_CREATE'])
async def test_alias_only_consumes_exact_authorized_self_mention(ninja, monkeypatch, event_type):
    await ninja.setup(name='白子')
    await grant(ninja)
    fallback = ninja.plugins.plugins['account_sharing'].module._instance

    async def reply_on_fallback(event):
        await event.reply('原有路由')

    monkeypatch.setattr(fallback, 'keyword_query', reply_on_fallback)

    async def say(name, **kwargs):
        return await ninja.say(name, user='MEMBERA', event_type=event_type, **kwargs)

    assert await say('  白子  ') == ['名称：白子', 'fake-login', SECRET]
    for text in ('白', '白子吧', '请问白子', '@BOT 白子'):
        assert await say(text) == ['原有路由']
    assert SECRET not in await say('白子', at_bot=False)
    assert SECRET not in await say('@BOT 白子', at_bot=False)
    assert SECRET not in await say('白子', at_bot=False, mentions=['MEMBERB'])
    assert await say('白子', mentions=['MEMBERB']) == ['原有路由']

    await ninja.setup(name='账号列表')
    await ninja.setup(name='改密 白子')
    await ninja.setup(name='授权查密')
    assert SECRET not in await say('账号列表')
    assert await say('改密 白子') == []
    assert SECRET not in await say('授权查密')
    assert await say('账号 改密 白子') == ['名称：改密 白子', 'fake-login', SECRET]


async def test_alias_hides_unavailable_accounts(ninja):
    await ninja.setup(name='白子')
    await ninja.setup(group='group-b', name='别群账号')
    allowed = await ninja.setup(name='可查询账号')
    account = await ninja.setup(name='停用账号')
    assert (await ninja.ninja_api('PATCH', 'accounts/' + account['id'], {'enabled': False}))[0] == 200
    for _ in range(2):
        refusal, = await ninja.say('白子', user='MEMBERB')
        assert '暂无查询权限' in refusal and '白子' not in refusal
    unknown = await ninja.say('不存在', user='MEMBERB')
    for name in ('别群账号', '停用账号'):
        assert await ninja.say(name, user='MEMBERB') == unknown
    notices = (await ninja.ninja_api('GET', 'notices'))[1]['data']
    assert len(notices) == 1 and notices[0]['count'] == 2

    await grant(ninja)
    await ninja.access.manage_access('bot-a', 'ninja3', 'revoke', function='query', group='group-a', member='MEMBERA')
    await ninja.access.manage_access(
        'bot-a', 'ninja3', 'grant', function='query', group='group-a', member='MEMBERA', resources=[allowed['id']],
    )
    assert (await ninja.say('可查询账号', user='MEMBERA'))[-1] == SECRET
    unknown = await ninja.say('不存在', user='MEMBERA')
    assert '暂无查询权限' in str(await ninja.say('白子', user='MEMBERA'))
    for name in ('别群账号', '停用账号'):
        assert await ninja.say(name, user='MEMBERA') == unknown
    assert len((await ninja.ninja_api('GET', 'notices'))[1]['data']) == 2

    await ninja.access.manage_access('bot-a', 'ninja3', 'deny', function='query', group='group-a', member='MEMBERA')
    assert await ninja.say('可查询账号', user='MEMBERA') == ['你暂无查询权限']
    assert await ninja.say('账号 可查询账号', user='MEMBERA') == ['你暂无查询权限']


async def test_duplicate_alias_falls_through(ninja, monkeypatch):
    await ninja.setup(name='白子')
    await grant(ninja)
    store = ninja.ninja().store
    project = store.project

    async def duplicate(self, *args, **kwargs):
        rows = await project(*args, **kwargs)
        return rows + rows

    monkeypatch.setattr(type(store), 'project', duplicate)
    assert await ninja.say('白子', user='MEMBERA') == await ninja.say('不存在', user='MEMBERA')


async def test_slash_management_commands_never_fall_through_to_a_password_query(ninja):
    await ninja.setup(name='白子')
    await grant(ninja)
    for command in ('账号详情 白子', '忍3改密 白子', '账号列表'):
        direct = await ninja.say(command, user='MEMBERA')
        assert direct and SECRET not in direct
        assert await ninja.say('/' + command, user='MEMBERA') == direct
