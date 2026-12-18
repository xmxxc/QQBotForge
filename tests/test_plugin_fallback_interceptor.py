from textwrap import dedent
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.module.hook import HookManager
from core.plugin import _dispatch, _loader
from core.plugin.manager import PluginManager


@pytest.mark.parametrize(
    ('content', 'settings', 'group_message', 'handled_expected', 'expected'),
    [
        ('status', {}, False, True, ['early', 'module', 'regular']),
        ('/status', {}, False, True, ['early', 'module', 'regular']),
        ('intercept', {}, False, True, ['early', 'module', 'interceptor']),
        ('unmatched', {}, False, True, ['early', 'module', 'interceptor', 'fallback']),
        ('module', {}, False, True, ['early', 'module']),
        ('intercept', {}, True, False, ['early']),
        ('intercept', {'non_at_message.enabled': True}, True, True, ['early', 'module', 'interceptor']),
        ('intercept', {'non_at_message.enabled': True, 'non_at_message.ignore_at_other_user': True}, True, False, ['early']),
    ],
)
async def test_fallback_interceptor_runs_between_handler_stages(tmp_path, monkeypatch, content, settings, group_message, handled_expected, expected):
    plugin_dir = tmp_path / 'plugins' / 'routing_fixture'
    plugin_dir.mkdir(parents=True)
    (plugin_dir / 'routes.py').write_text(dedent("""
        from core.plugin.decorators import handler, interceptor

        @interceptor()
        async def early(event):
            event.calls.append('early')

        @handler(r'^/status$')
        async def regular(event, match):
            event.calls.append('regular')

        @interceptor(fallback=True)
        async def late(event):
            event.calls.append('interceptor')
            return event.content == 'intercept'

        @handler(r'.+', fallback=True)
        async def fallback(event, match):
            event.calls.append('fallback')
    """), encoding='utf-8')
    monkeypatch.setattr(_loader, '_install_deps', AsyncMock())
    monkeypatch.setattr(_dispatch.cfg, 'get_bot_setting', lambda appid, key, default: settings.get(key, default))

    async def before_handler(event):
        event.calls.append('module')
        return None if event.content == 'module' else event

    hooks = HookManager()
    hooks.register('before_handler', before_handler, owner='routing_fixture')
    monkeypatch.setattr(_dispatch, '_hook_manager', lambda: hooks)
    replies = AsyncMock()
    event = SimpleNamespace(
        event_type='GROUP_MESSAGE_CREATE' if group_message else 'C2C_MESSAGE_CREATE',
        appid='fixture', user_id='user', group_id='group' if group_message else '',
        is_group=group_message, is_direct=not group_message, is_channel=False,
        is_at_other_user=settings.get('non_at_message.ignore_at_other_user', False),
        content=content, calls=[], reply=replies,
    )
    tasks = []
    spawn = _dispatch.spawn

    def track_task(coro):
        task = spawn(coro)
        tasks.append(task)
        return task

    monkeypatch.setattr(_dispatch, 'spawn', track_task)
    manager = PluginManager(str(plugin_dir.parent))
    await manager.reload('routing_fixture')
    try:
        handled = await manager.dispatch(event, sender=None)
        for task in tasks:
            await task
        assert handled is handled_expected
        assert event.calls == expected
        replies.assert_not_awaited()
    finally:
        await manager.unload('routing_fixture')
