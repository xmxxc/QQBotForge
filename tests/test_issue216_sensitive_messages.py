"""Exercise sensitive messages through the regular application and sender entry points."""

import asyncio
import json
import logging
import sys
import time
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core.application import Application
from core.base import console
from core.base.config import cfg
from core.base.logger import PLUGIN, get_logger, report_error
from core.message.event import Event
from core.message.sender import MessageSender
from core.module.connection_status import ConnectionCapabilities
from core.module.manager import ModuleContext
from core.network.websocket import WSClient
from core.plugin._blacklist import _BLACKLIST_CACHE, _BlacklistMixin
from core.plugin._dispatch import _DispatchMixin
from core.server.webhook import WebhookHandler
from core.storage.log import LogService
from web import ws
from web.setup import _push_console_line
from web.tools._database import browser
from web.tools._message import shared
from web.tools._message.handlers import handle_get_chat_history

APPID = '216'
PREFIX = '/example-seal'
TOKEN = 'SYNTHETIC_216_9A64DCE2'
OPERATION = 'example.seal'


def initialize_config(monkeypatch, tmp_path):
    monkeypatch.setattr(cfg, '_ready', False)
    cfg.init(tmp_path)


@pytest.fixture
def app(monkeypatch, tmp_path):
    application = Application()
    bot = SimpleNamespace(appid=APPID, name='test', sender=Mock(), log_service=Mock(reserve_sync=Mock(return_value=None), has_sensitive_reference=Mock(return_value=False)))
    application._bot_registry = SimpleNamespace(get=lambda appid: bot if appid == APPID else None)
    application._plugin_manager = SimpleNamespace(dispatch=AsyncMock())
    application._enqueue_track = Mock(return_value=None)
    application._record_full_access_group = Mock()
    application._web_log_cb = Mock()
    initialize_config(monkeypatch, tmp_path)
    original = cfg.get

    def get(section, key='', default=None):
        if (section, key) == ('settings', 'message.sensitive_inputs'):
            return {OPERATION: PREFIX}
        return original(section, key, default)

    monkeypatch.setattr(cfg, 'get', get)
    return application, bot, ModuleContext('example', tmp_path / 'example', application.hook_manager)


def event_for(event_type, text, **fields):
    return Event.from_websocket(APPID, {
        'op': 0, 't': event_type, 'id': 'event-216',
        'd': {
            'id': 'message-216', 'content': text,
            'author': {'user_openid': 'actor', 'member_openid': 'actor'},
            **({'group_openid': 'target'} if event_type.startswith('GROUP_') else {}),
            **fields,
        },
    })


def bot_event_for(event_type, text, *, message_id='', **fields):
    return event_for(
        event_type,
        text,
        id=message_id or 'message-216',
        author={'user_openid': 'bot-user', 'member_openid': 'bot-user', 'bot': True},
        **fields,
    )


@pytest.mark.parametrize('event_type,mention', [
    ('C2C_MESSAGE_CREATE', ''),
    ('GROUP_AT_MESSAGE_CREATE', '<@!BOT123> '),
    ('GROUP_MESSAGE_CREATE', '<@BOT123> '),
])
async def test_disabled_handler_still_redacts_before_general_dispatch(app, caplog, event_type, mention):
    application, bot, _ = app
    event = event_for(event_type, f'{mention}{PREFIX}{TOKEN}')
    broad_hook = AsyncMock(return_value=event)
    application.hook_manager.register('before_event', broad_hook)

    application._prepare_event(event)
    assert TOKEN not in repr(event)
    await application._on_event(event)

    kind, row = bot.log_service.add_sync.call_args.args
    assert kind == 'message'
    assert row['user_id'] == 'actor'
    assert row['content'] == '[敏感消息]'
    assert row['raw_message'] == ''
    assert row['context']['sensitive']['operation'] == OPERATION
    assert row['context']['sensitive']['status'] == 'unavailable'
    assert TOKEN not in repr(application._web_log_cb.call_args_list)
    assert TOKEN not in caplog.text
    assert application._enqueue_track.call_count == 1
    broad_hook.assert_not_awaited()
    application._plugin_manager.dispatch.assert_not_awaited()


async def test_enabled_handler_and_unload(app):
    application, bot, ctx = app
    handler = AsyncMock(return_value=True)

    async def process(event, sender):
        return await handler(event, sender)

    ctx.register_sensitive_input_handler(OPERATION, process)
    event = event_for('C2C_MESSAGE_CREATE', f'{PREFIX} {TOKEN}')
    await application._on_event(event)
    handler.assert_awaited_once_with(event, bot.sender)
    assert bot.log_service.add_sync.call_args.args[1]['context']['sensitive']['status'] == 'success'

    ctx._close_subscriptions()
    await application._on_event(event_for('C2C_MESSAGE_CREATE', f'{PREFIX} {TOKEN}'))
    assert handler.await_count == 1


@pytest.mark.parametrize('success', [True, False])
async def test_marked_group_send_preserves_return_and_redacts(success, monkeypatch, tmp_path):
    initialize_config(monkeypatch, tmp_path)
    sender = MessageSender(SimpleNamespace(_appid=APPID, appid=APPID))
    sender._log_service = Mock()
    sender._web_log_cb = Mock()
    response = {'id': 'sent-216', 'message': TOKEN}
    post = AsyncMock(return_value=(success, response))
    monkeypatch.setattr(MessageSender, 'post_json', post)
    check = Mock(return_value=True)

    ok, data, payload = await sender.send_to_group('target', TOKEN, sensitive=True, send_check=check)

    assert (ok, data) == (success, response)
    assert (payload.get('markdown') or payload)['content'].startswith(TOKEN)
    assert post.call_args.kwargs['send_check'] is check
    kind, row = sender._log_service.add_sync.call_args.args
    assert kind == ('message' if success else 'error')
    assert row['context']['sensitive']['target_id'] == 'target'
    assert row['content'] == '[敏感消息]'
    assert row.get('raw_message', '') == ''
    assert row['context']['sensitive']['status'] == ('success' if success else 'failure')
    assert TOKEN not in repr(sender._log_service.add_sync.mock_calls)
    assert TOKEN not in repr(sender._web_log_cb.mock_calls)


@pytest.mark.parametrize(('outcome', 'status'), [
    ('malformed', 'rejected'), ('unauthorized', 'rejected'), ('expired', 'rejected'),
    ('no session', 'rejected'), ('exception', 'failure'),
])
async def test_handler_refusal_or_exception_stays_out_of_logs(app, monkeypatch, caplog, outcome, status):
    application, bot, ctx = app
    event = event_for('C2C_MESSAGE_CREATE', f'{PREFIX} {TOKEN}')
    callbacks = []
    monkeypatch.setattr('core.base.logger._error_callbacks', [callbacks.append])

    async def process(event, sender):
        assert TOKEN in event.content
        get_logger(PLUGIN, 'example').debug('received %s', event.content)
        report_error(PLUGIN, 'example', RuntimeError(event.content), {'appid': APPID, 'raw': event.raw})
        if outcome == 'exception':
            raise RuntimeError(event.content)
        return False

    ctx.register_sensitive_input_handler(OPERATION, process)
    with caplog.at_level(logging.DEBUG):
        await application._on_event(event)

    assert bot.log_service.add_sync.call_args.args[1]['context']['sensitive']['status'] == status
    assert TOKEN not in caplog.text
    assert TOKEN not in repr(callbacks)
    assert TOKEN not in repr(application._web_log_cb.call_args_list)
    application._plugin_manager.dispatch.assert_not_awaited()


async def test_websocket_debug_preview_and_webhook_ingress(app, caplog):
    application, bot, _ = app
    payload = event_for('GROUP_MESSAGE_CREATE', f'<@BOT123> {PREFIX} {TOKEN}').raw
    client = WSClient(APPID, Mock(), application._on_event, ack_interaction=AsyncMock(),
                      on_event_received=application._prepare_event,
                      connection_status=application.hook_manager.connection_status)
    try:
        with caplog.at_level(logging.DEBUG):
            await client._on_dispatch(payload)
            await asyncio.wait_for(client._event_queue.join(), timeout=2)
        assert bot.log_service.add_sync.call_count == 1
        assert '[敏感消息]' in caplog.text
        assert TOKEN not in caplog.text
    finally:
        await client.close()

    completed = asyncio.Event()

    async def dispatch(event):
        await application._on_event(event)
        completed.set()

    handler = WebhookHandler({APPID: bot}, dispatch, on_event_received=application._prepare_event)
    bot.secret = 'a' * 32
    body = json.dumps(payload).encode()
    timestamp = str(int(time.time()))
    key = Ed25519PrivateKey.from_private_bytes(bot.secret.encode())
    headers = {'X-Bot-Appid': APPID}
    request = SimpleNamespace(read=AsyncMock(return_value=body), headers=headers, query={})
    assert (await handler.handle(request)).status == 401
    assert not completed.is_set()
    headers['X-Signature-Timestamp'] = timestamp
    headers['X-Signature-Ed25519'] = key.sign(timestamp.encode() + body).hex()
    result = await handler.handle(request)
    assert result.status == 200
    await asyncio.wait_for(completed.wait(), timeout=2)
    assert bot.log_service.add_sync.call_count == 2
    assert TOKEN not in repr(bot.log_service.add_sync.call_args_list)


@pytest.mark.parametrize('record_raw', [True, False])
async def test_sqlite_history_raw_and_quote_preview_share_redaction(app, monkeypatch, tmp_path, record_raw):
    application, bot, _ = app
    original = cfg.get

    def get(section, key=None, default=None):
        if (section, key) == ('settings', 'logging.record_raw_message'):
            return record_raw
        return original(section, key, default)

    monkeypatch.setattr(cfg, 'get', get)
    monkeypatch.setattr(shared, '_bot_manager', SimpleNamespace(_bots={APPID: bot}))
    monkeypatch.setattr(browser, '_base_dir', str(tmp_path))
    log_dir = tmp_path / 'data' / cfg.get('settings', 'logging.dir', 'log')
    store = LogService(str(log_dir), APPID, retention_days=0)
    bot.log_service = store
    sender = MessageSender(SimpleNamespace(appid=APPID))
    sender.bind_instance(log_service=store)
    sender._web_log_cb = application._web_log_cb
    monkeypatch.setattr(MessageSender, 'post_json', AsyncMock(return_value=(True, {
        'id': 'sent-216', 'ext_info': {'ref_idx': 'ref-216'}, 'echo': TOKEN,
    })))
    try:
        await store.start()
        await application._on_event(event_for('GROUP_MESSAGE_CREATE', f'{PREFIX} {TOKEN}'))
        await sender.send_to_group('target', TOKEN, sensitive=True, sensitive_actor_id='actor')
        assert await store._flush_all()
    finally:
        await store.shutdown()

    # Verify reference IDs survive a fresh log service and the bare sent token in a quote
    # needs neither the original payload nor the incoming command prefix.
    store = LogService(str(log_dir), APPID, retention_days=0)
    bot.log_service = store
    try:
        await store.start()
        await application._on_event(event_for(
            'GROUP_MESSAGE_CREATE', 'quote of sensitive message', id='quoted-216',
            msg_elements=[{'msg_idx': 'ref-216', 'content': TOKEN}],
        ))
        for field, value in (
            ('message_reference', {'message_id': 'sent-216'}),
            ('message_reference_id', 'ref-216'),
            ('reference_message_id', 'sent-216'),
        ):
            quote = event_for('GROUP_MESSAGE_CREATE', 'another quote', id=field,
                              msg_elements=[{'content': TOKEN}])
            quote.raw[field] = value
            await application._on_event(quote)
        await application._on_event(event_for(
            'GROUP_MESSAGE_CREATE', 'ordinary message', id='ordinary-216',
            msg_elements=[{'msg_idx': 'ordinary-ref', 'content': 'ordinary quote'}],
        ))
        assert await store._flush_all()

        rows = store.query('message', 'SELECT * FROM log ORDER BY id')
        assert len(rows) == 7
        assert TOKEN not in json.dumps(rows)
        assert [row['content'] for row in rows] == [
            '[敏感消息]', '[敏感消息]',
            'quote of sensitive message', 'another quote', 'another quote', 'another quote',
            'ordinary message',
        ]
        assert [row['raw_message'] for row in rows[:2]] == ['', '']
        assert all(TOKEN not in (row['raw_message'] or '') for row in rows[2:6])
        assert TOKEN not in repr(application._web_log_cb.call_args_list)
        assert application._plugin_manager.dispatch.await_count == 5

        fields = {'chat_type': 'group', 'chat_id': 'target', 'appid': APPID, 'include_raw': True}
        request = SimpleNamespace(json=AsyncMock(return_value=fields))
        history = json.loads((await handle_get_chat_history(request)).text)['data']['messages']
        assert TOKEN not in json.dumps(history)
        assert len(history) == 7
        assert [entry['content'] for entry in history] == [
            '[敏感消息]', '[敏感消息]',
            'quote of sensitive message', 'another quote', 'another quote', 'another quote',
            'ordinary message',
        ]
        for entry in history[:2]:
            assert not entry['raw_available']
            assert entry['reference'] is None
        for entry in history[2:6]:
            assert bool(entry['raw_available']) is record_raw
            assert TOKEN not in json.dumps(entry['reference'])
        assert bool(history[6]['raw_available']) is record_raw
        if record_raw:
            assert history[6]['reference']['text'] == 'ordinary quote'
        request.json.return_value = {**fields, 'raw_id': history[1]['id'], 'date': history[1]['date']}
        assert json.loads((await handle_get_chat_history(request)).text)['data']['raw_message'] == ''

        stats = store.message_statistics()
        assert (stats['total_messages'], stats['received_messages'], stats['sent_messages']) == (7, 6, 1)

        # The database panel exports these SQL results as CSV in the browser.
        export = await browser.handle_execute_sql(SimpleNamespace(json=AsyncMock(return_value={
            'path': store._resolve_db_path('message'), 'sql': 'SELECT * FROM log ORDER BY id',
        })))
        assert export.status == 200
        assert TOKEN not in export.text
        assert len(json.loads(export.text)['data']['rows']) == 7
    finally:
        await store.shutdown()


async def test_sensitive_send_check_blocks_transport_and_exception_cannot_escape(app, monkeypatch, caplog):
    application, bot, _ = app
    client = SimpleNamespace(request=AsyncMock())
    token_manager = SimpleNamespace(appid=APPID, get_token=AsyncMock(return_value='synthetic-transport-token'))
    sender = MessageSender(token_manager)
    sender.bind_instance(log_service=bot.log_service)
    sender._web_log_cb = application._web_log_cb
    monkeypatch.setattr(MessageSender, '_ensure_client', AsyncMock(return_value=client))

    ok, data, _ = await sender.send_to_group('target', TOKEN, sensitive=True, send_check=lambda: False)
    assert not ok and data
    client.request.assert_not_awaited()
    kind, row = bot.log_service.add_sync.call_args.args
    assert kind == 'framework'
    assert json.loads(row['content'])['sensitive']['status'] == 'blocked'

    token_manager.get_token.side_effect = RuntimeError(TOKEN)
    with pytest.raises(RuntimeError, match='敏感消息发送异常') as exc:
        await sender.send_to_group('target', TOKEN, sensitive=True)
    assert exc.value.__context__ is None
    assert bot.log_service.add_sync.call_args.args[1]['context']['sensitive']['status'] == 'failure'
    assert TOKEN not in repr(application._web_log_cb.call_args_list)
    assert TOKEN not in repr(bot.log_service.add_sync.call_args_list)
    assert TOKEN not in caplog.text


@pytest.mark.parametrize('cancel', [True, False])
async def test_sensitive_reply_respects_before_send_and_hides_event(app, monkeypatch, cancel):
    application, bot, _ = app
    sender = MessageSender(SimpleNamespace(appid=APPID))
    sender.bind_instance(log_service=bot.log_service)
    post = AsyncMock(return_value=(True, {'id': 'synthetic-reply'}))
    monkeypatch.setattr(MessageSender, 'post_json', post)
    monkeypatch.setattr('core.message._sender_log._get_hooks', lambda: application.hook_manager)
    event = event_for('C2C_MESSAGE_CREATE', f'{PREFIX} {TOKEN}')
    application._prepare_event(event)
    observed = []

    async def apply_policy(data):
        observed.append(data)
        if cancel:
            return None
        data['payload']['content'] = 'hook edit'
        return data

    application.hook_manager.register('before_send', apply_policy)
    send_check = Mock(return_value=True)
    reply = await sender.reply(event, TOKEN, sensitive=True, send_check=send_check)
    assert len(observed) == 1
    safe = observed[0]
    assert safe['sensitive'] and safe['event'].user_id == 'actor'
    assert safe['event'].raw is None
    assert safe['event'].content == safe['event'].raw_content == safe['content'] == '[敏感消息]'
    assert TOKEN not in repr(safe)
    if cancel:
        assert reply is None
        post.assert_not_awaited()
        send_check.assert_not_called()
        kind, row = bot.log_service.add_sync.call_args.args
        assert kind == 'framework'
        assert json.loads(row['content'])['sensitive']['status'] == 'blocked'
    else:
        assert reply == {'id': 'synthetic-reply'}
        assert (post.call_args.args[1].get('markdown') or post.call_args.args[1])['content'].startswith(TOKEN)
        assert post.call_args.kwargs['send_check'] is send_check


async def test_handler_console_and_realtime_broadcast(app, monkeypatch):
    application, _, ctx = app
    stream_out, stream_err = StringIO(), StringIO()
    monkeypatch.setattr(sys, 'stdout', stream_out)
    monkeypatch.setattr(sys, 'stderr', stream_err)
    monkeypatch.setattr(console, '_installed', False)
    monkeypatch.setattr(console, '_lines', [])
    monkeypatch.setattr(console, '_callbacks', [])
    broadcast = ws.WSBroadcast()
    monkeypatch.setattr(ws, '_broadcast', broadcast)
    received = asyncio.Queue()
    broadcast.sse_queues.add(received)
    application._web_log_cb = ws.push_log
    console.install()
    console.on_line(_push_console_line)

    async def process(event, sender):
        print(event.content, end='')
        sys.stderr.write(event.content)
        return True

    ctx.register_sensitive_input_handler(OPERATION, process)
    try:
        await application._on_event(event_for('C2C_MESSAGE_CREATE', f'{PREFIX} {TOKEN}'))
        print('ordinary console')
        await application._on_event(event_for('C2C_MESSAGE_CREATE', 'ordinary body'))
        payloads = [json.loads(await asyncio.wait_for(received.get(), timeout=2))['data'] for _ in range(5)]
        assert TOKEN not in stream_out.getvalue() + stream_err.getvalue()
        assert TOKEN not in repr(console.get_lines()) + json.dumps(payloads)
        assert [entry['content'] for entry in payloads if entry['log_type'] == 'console'] == [
            '[敏感消息]', '[敏感消息]', 'ordinary console',
        ]
        assert {entry['stream'] for entry in payloads if entry['log_type'] == 'console'} == {'stdout', 'stderr'}
        assert [entry['content'] for entry in payloads if entry['log_type'] == 'message'] == ['[敏感消息]', 'ordinary body']
    finally:
        task = broadcast._drain_task
        broadcast.clear()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)


async def test_sensitive_recovery_withheld_matching_event_fails_closed(app):
    application, bot, ctx = app
    manager = application.hook_manager.connection_status
    ws_client = WSClient(APPID, Mock(), application._on_event, ack_interaction=AsyncMock(),
                         on_event_received=application._prepare_event, connection_status=manager)
    webhook = manager._register(APPID, 'webhook')
    bot.observe_webhook = lambda sequence: webhook.context
    callback_events = []
    finished = asyncio.Event()

    async def consume(delivery):
        callback_events.append(delivery.event.raw['d']['content'])
        assert delivery.acknowledge()
        if len(callback_events) == 2:
            finished.set()

    options = {'event_types': {'C2C_MESSAGE_CREATE'}, 'appid': APPID}
    parent = ctx.subscribe_recovery_events(consume, **options)
    dependent = ctx.subscribe_recovery_events(consume, depends_on=(parent,), **options)
    ws_client._status.capabilities = ConnectionCapabilities(True, True, True, 'qq_official_ws')
    ws_client._auth_mode = 'identify'
    try:
        await ws_client._on_dispatch({'t': 'READY', 'd': {'session_id': 'synthetic-session'}})
        for subscription in (parent, dependent):
            assert subscription.establish(subscription.get_status(APPID))
        before = parent.get_status(APPID)

        async def dispatch_ws(sequence, text):
            ws_client._status.update_context(sequence=sequence, receive_index=sequence)
            await ws_client._on_dispatch(event_for('C2C_MESSAGE_CREATE', text, id=str(sequence)).raw)
            await asyncio.wait_for(ws_client._event_queue.join(), timeout=2)

        # 敏感正文被隔离；声明了该消息类型的订阅收不到必投事件，必须按自身来源失效关闭。
        await dispatch_ws(2, f'{PREFIX} {TOKEN}')
        assert not callback_events
        assert parent.get_status(APPID).revision > before.revision
        assert not parent.get_status(APPID).ready
        assert not dependent.get_status(APPID).ready

        # 普通事件仍照常投递，但失败保持到显式重建基线。
        await dispatch_ws(3, 'ordinary after sensitive')
        await asyncio.wait_for(finished.wait(), timeout=2)
        await asyncio.wait_for(asyncio.gather(*parent._workers, *dependent._workers), timeout=2)
        assert callback_events == ['ordinary after sensitive'] * 2
        assert not parent.get_status(APPID).ready
        assert not dependent.get_status(APPID).ready
    finally:
        ctx._close_subscriptions()
        await ws_client.close()


class _PermissionChecker(_BlacklistMixin, _DispatchMixin):
    """复用真实黑名单/维护/非@权限判断的最小插件管理器替身。"""

    def __init__(self, appid):
        self._appid = appid


@pytest.mark.parametrize(('setting', 'label'), [
    ({'blacklist.user_list': {'actor': 'blocked by test'}}, 'blacklist'),
    ({'maintenance.enabled': True}, 'maintenance'),
    ({'non_at_message.enabled': False, 'non_at_message.group_whitelist': []}, 'non_at'),
])
async def test_sensitive_handler_respects_framework_permissions(app, monkeypatch, setting, label):
    application, bot, ctx = app
    application._plugin_manager = _PermissionChecker(APPID)
    _BLACKLIST_CACHE.clear()
    handler = AsyncMock(return_value=True)
    ctx.register_sensitive_input_handler(OPERATION, handler)

    defaults = {
        'maintenance.enabled': False,
        'blacklist.user_list': {},
        'blacklist.group_list': {},
        'blacklist.reply': True,
        'maintenance.reply': True,
        'non_at_message.enabled': True,
        'non_at_message.group_whitelist': [],
        'non_at_message.ignore_bot_sender': False,
    }

    def get_bot_setting(appid, key, default=None):
        if appid == APPID and key in setting:
            return setting[key]
        return defaults.get(key, default)

    monkeypatch.setattr(cfg, 'get_bot_setting', get_bot_setting)
    monkeypatch.setattr(cfg, 'get_bot_config', lambda appid: {'appid': APPID, 'owner_ids': []} if appid == APPID else None)

    await application._on_event(event_for('GROUP_MESSAGE_CREATE', f'{PREFIX} {TOKEN}'))
    kind, row = bot.log_service.add_sync.call_args.args
    assert kind == 'message'
    assert row['content'] == '[敏感消息]'
    assert row['context']['sensitive']['status'] == 'rejected'
    assert row['context']['sensitive']['operation'] == OPERATION
    handler.assert_not_awaited()
    assert TOKEN not in repr(application._web_log_cb.call_args_list)


async def test_handler_runs_format_identity_and_session_conditions(app, monkeypatch, caplog):
    application, bot, ctx = app
    sessions = {TOKEN: 'live-session'}
    authorized = {'operator-a'}
    reasons = []

    async def process(event, sender):
        body = event.content.removeprefix(PREFIX).strip()
        token, sep, session = body.partition(':')
        if not token or not sep or not session:
            reasons.append('malformed')
            return False
        if event.user_id not in authorized:
            reasons.append('unauthorized')
            return False
        if session == 'expired':
            reasons.append('expired')
            return False
        if sessions.get(token) != session:
            reasons.append('no-session')
            return False
        return True

    ctx.register_sensitive_input_handler(OPERATION, process)

    def event_as(text, actor='actor'):
        return event_for('C2C_MESSAGE_CREATE', text, author={'user_openid': actor, 'member_openid': actor})

    cases = [
        (f'{PREFIX} malformed', 'actor'),
        (f'{PREFIX} {TOKEN}:live-session', 'actor'),          # 权限不足
        (f'{PREFIX} {TOKEN}:expired', 'operator-a'),          # 过期
        (f'{PREFIX} {TOKEN}:missing-session', 'operator-a'),  # 无会话
    ]
    for text, actor in cases:
        await application._on_event(event_as(text, actor))
        row = bot.log_service.add_sync.call_args.args[1]
        assert row['context']['sensitive']['status'] == 'rejected'
        assert row['content'] == '[敏感消息]'

    assert reasons == ['malformed', 'unauthorized', 'expired', 'no-session']
    assert TOKEN not in caplog.text
    assert TOKEN not in repr(application._web_log_cb.call_args_list)
    assert TOKEN not in repr(bot.log_service.add_sync.call_args_list)
    application._plugin_manager.dispatch.assert_not_awaited()


async def test_pending_sensitive_send_redacts_echo_and_reference(app, monkeypatch, tmp_path):
    application, bot, _ = app
    monkeypatch.setattr(shared, '_bot_manager', SimpleNamespace(_bots={APPID: bot}))
    monkeypatch.setattr(browser, '_base_dir', str(tmp_path))
    log_dir = tmp_path / 'data' / 'log'
    store = LogService(str(log_dir), APPID, retention_days=0)
    bot.log_service = store
    sender = MessageSender(SimpleNamespace(appid=APPID))
    sender.bind_instance(log_service=store)
    sender._web_log_cb = application._web_log_cb

    gate = asyncio.Event()

    async def paused_post(endpoint, payload, send_check=None):
        await gate.wait()
        return True, {'id': 'sent-216', 'ext_info': {'ref_idx': 'ref-216'}}

    monkeypatch.setattr(MessageSender, 'post_json', paused_post)

    try:
        await store.start()
        send_task = asyncio.create_task(
            sender.send_to_group('target', TOKEN, sensitive=True, sensitive_actor_id='actor')
        )
        await asyncio.sleep(0.05)
        assert not send_task.done()

        await application._on_event(bot_event_for('GROUP_MESSAGE_CREATE', TOKEN, message_id='echo-216'))
        await application._on_event(event_for(
            'GROUP_MESSAGE_CREATE', 'quote in flight', id='quote-216',
            msg_elements=[{'content': TOKEN}],
        ))

        gate.set()
        ok, data, _ = await send_task
        assert ok and data['id'] == 'sent-216'
        assert await store._flush_all()

        rows = store.query('message', 'SELECT * FROM log ORDER BY id')
        assert sorted(row['content'] for row in rows) == ['[敏感消息]', '[敏感消息]', 'quote in flight']
        assert TOKEN not in json.dumps(rows)
        assert TOKEN not in repr(application._web_log_cb.call_args_list)

        fields = {'chat_type': 'group', 'chat_id': 'target', 'appid': APPID, 'include_raw': True}
        history = json.loads((await handle_get_chat_history(
            SimpleNamespace(json=AsyncMock(return_value=fields)),
        )).text)['data']['messages']
        assert len(history) == 3
        assert TOKEN not in json.dumps(history)
    finally:
        await store.shutdown()


@pytest.mark.parametrize('record_raw', [True, False])
async def test_late_bot_echo_after_success_is_fully_redacted(app, monkeypatch, tmp_path, caplog, record_raw):
    application, bot, _ = app
    original = cfg.get

    def get(section, key=None, default=None):
        if (section, key) == ('settings', 'logging.record_raw_message'):
            return record_raw
        return original(section, key, default)

    monkeypatch.setattr(cfg, 'get', get)
    monkeypatch.setattr(shared, '_bot_manager', SimpleNamespace(_bots={APPID: bot}))
    monkeypatch.setattr(browser, '_base_dir', str(tmp_path))
    log_dir = tmp_path / 'data' / 'log'
    store = LogService(str(log_dir), APPID, retention_days=0)
    bot.log_service = store
    sender = MessageSender(SimpleNamespace(appid=APPID))
    sender.bind_instance(log_service=store)
    sender._web_log_cb = application._web_log_cb
    monkeypatch.setattr(MessageSender, 'post_json', AsyncMock(return_value=(True, {
        'id': 'sent-216', 'ext_info': {'ref_idx': 'ref-216'},
    })))
    try:
        await store.start()
        ok, data, _ = await sender.send_to_group('target', TOKEN, sensitive=True, sensitive_actor_id='actor')
        assert ok and data['id'] == 'sent-216'
        assert await store._flush_all()

        echo = bot_event_for('GROUP_MESSAGE_CREATE', TOKEN, message_id='sent-216').raw
        client = WSClient(APPID, Mock(), application._on_event, ack_interaction=AsyncMock(),
                          on_event_received=application._prepare_event,
                          connection_status=application.hook_manager.connection_status)
        try:
            with caplog.at_level(logging.DEBUG):
                await client._on_dispatch(echo)
                await asyncio.wait_for(client._event_queue.join(), timeout=2)
            assert TOKEN not in caplog.text
        finally:
            await client.close()
        assert await store._flush_all()

        rows = store.query('message', 'SELECT * FROM log ORDER BY id')
        assert [row['content'] for row in rows] == ['[敏感消息]', '[敏感消息]']
        assert all(row['raw_message'] == '' for row in rows)
        assert TOKEN not in json.dumps(rows)
        assert TOKEN not in repr(application._web_log_cb.call_args_list)
        application._plugin_manager.dispatch.assert_not_awaited()
    finally:
        await store.shutdown()


@pytest.mark.parametrize('second_target', ['group-a', 'group-b'], ids=['same-target', 'different-target'])
async def test_overlapping_same_body_sends_keep_later_echo_protected(app, monkeypatch, tmp_path, second_target):
    application, bot, _ = app
    monkeypatch.setattr(shared, '_bot_manager', SimpleNamespace(_bots={APPID: bot}))
    monkeypatch.setattr(browser, '_base_dir', str(tmp_path))
    log_dir = tmp_path / 'data' / 'log'
    store = LogService(str(log_dir), APPID, retention_days=0)
    bot.log_service = store
    sender = MessageSender(SimpleNamespace(appid=APPID))
    sender.bind_instance(log_service=store)
    sender._web_log_cb = application._web_log_cb

    first_gate = asyncio.Event()
    second_gate = asyncio.Event()
    calls = {'n': 0}

    async def paused_post(endpoint, payload, send_check=None):
        calls['n'] += 1
        if calls['n'] == 1:
            await first_gate.wait()
            return True, {'id': 'sent-a', 'ext_info': {'ref_idx': 'ref-a'}}
        await second_gate.wait()
        return True, {'id': 'sent-b', 'ext_info': {'ref_idx': 'ref-b'}}

    monkeypatch.setattr(MessageSender, 'post_json', paused_post)

    try:
        await store.start()
        first = asyncio.create_task(sender.send_to_group('group-a', TOKEN, sensitive=True, sensitive_actor_id='actor'))
        second = asyncio.create_task(sender.send_to_group(second_target, TOKEN, sensitive=True, sensitive_actor_id='actor'))
        await asyncio.sleep(0.05)
        assert not first.done() and not second.done()

        first_gate.set()
        ok, data, _ = await first
        assert ok and data['id'] == 'sent-a'
        assert not second.done()

        await application._on_event(bot_event_for('GROUP_MESSAGE_CREATE', TOKEN, message_id='sent-b', group_openid=second_target))
        await application._on_event(event_for(
            'GROUP_MESSAGE_CREATE', 'quote still in flight', id='quote-2',
            msg_elements=[{'content': TOKEN}],
        ))

        second_gate.set()
        ok, data, _ = await second
        assert ok and data['id'] == 'sent-b'
        assert await store._flush_all()

        rows = store.query('message', 'SELECT * FROM log ORDER BY id')
        assert sorted(row['content'] for row in rows) == ['[敏感消息]', '[敏感消息]', '[敏感消息]', 'quote still in flight']
        assert TOKEN not in json.dumps(rows)
        assert TOKEN not in repr(application._web_log_cb.call_args_list)
    finally:
        await store.shutdown()


async def test_ordinary_user_same_body_is_not_swallowed(app, monkeypatch, tmp_path):
    application, bot, _ = app
    monkeypatch.setattr(shared, '_bot_manager', SimpleNamespace(_bots={APPID: bot}))
    monkeypatch.setattr(browser, '_base_dir', str(tmp_path))
    log_dir = tmp_path / 'data' / 'log'
    store = LogService(str(log_dir), APPID, retention_days=0)
    bot.log_service = store
    sender = MessageSender(SimpleNamespace(appid=APPID))
    sender.bind_instance(log_service=store)
    sender._web_log_cb = application._web_log_cb

    gate = asyncio.Event()

    async def paused_post(endpoint, payload, send_check=None):
        await gate.wait()
        return True, {'id': 'sent-216'}

    monkeypatch.setattr(MessageSender, 'post_json', paused_post)

    try:
        await store.start()
        send_task = asyncio.create_task(
            sender.send_to_group('target', TOKEN, sensitive=True, sensitive_actor_id='actor')
        )
        await asyncio.sleep(0.05)
        assert not send_task.done()

        await application._on_event(event_for('GROUP_MESSAGE_CREATE', TOKEN, id='ordinary-user-echo'))

        gate.set()
        ok, data, _ = await send_task
        assert ok and data['id'] == 'sent-216'
        assert await store._flush_all()

        rows = store.query('message', 'SELECT * FROM log ORDER BY id')
        assert TOKEN in [row['content'] for row in rows]
        assert '[敏感消息]' in [row['content'] for row in rows]
        application._plugin_manager.dispatch.assert_awaited_once()
    finally:
        await store.shutdown()


async def test_ws_overflow_keeps_sensitive_messages_and_quotes_off_disk_in_fifo_order(app, monkeypatch):
    from core.network._ws_overflow import WSOverflow

    application, bot, _ = app
    bot.log_service.has_sensitive_reference.side_effect = lambda refs: 'protected-id' in refs
    queue = WSOverflow()
    write = Mock(wraps=queue._write)
    monkeypatch.setattr(queue, '_write', write)
    try:
        incoming = [
            event_for('C2C_MESSAGE_CREATE', 'first'),
            event_for('C2C_MESSAGE_CREATE', f'{PREFIX} {TOKEN}'),
            event_for('C2C_MESSAGE_CREATE', 'quote', message_reference={'message_id': 'protected-id'}),
            event_for('C2C_MESSAGE_CREATE', 'last'),
        ]
        for event in incoming:
            assert queue.put(event, application._prepare_event)
        received = [await queue.take() for _ in incoming]
        assert [event.content for event in received] == [event.content for event in incoming]
        assert received[1].is_sensitive
        assert received[2].has_sensitive_reference
        assert write.call_count == 2
        assert all(TOKEN.encode() not in call.args[0] and b'protected-id' not in call.args[0] for call in write.call_args_list)
        assert not queue.pending and queue._bytes == 0
    finally:
        await queue.close()
