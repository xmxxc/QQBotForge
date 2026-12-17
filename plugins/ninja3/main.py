"""忍者必须死3 plugin: extension routes, owner page and QQ entry points."""

import re
from pathlib import Path

from aiohttp import web

from core.application import get_app
from core.message.sensitive import NINJA3_SYNC_OPERATION
from core.plugin import context
from core.plugin.decorators import handler, interceptor, on_load, on_unload
from core.plugin.web_pages import register_page, register_route, unregister_page, unregister_route

from .password_sync import CALLBACK
from .service import PREFIX, UNAVAILABLE, Ninja3

__plugin_meta__ = {'name': '忍者必须死3', 'description': '主人维护账号，授权成员在开放群内查询', 'version': '1.0.0'}
_ctx = context.ctx
_instance = None


@register_route('*', PREFIX + '*', auth=True)
async def web_entry(request):
    if _instance is None:
        return web.json_response({'success': False, 'error': UNAVAILABLE}, status=503)
    response = await _instance.http(request)
    response.headers['Cache-Control'] = 'no-store'
    return response


register_page('ninja3', '忍者必须死3', source_name='ninja3', html_file=str(Path(__file__).with_name('page.html')))


async def group_state_available(source):
    if _instance is not None and _instance.active:
        _instance.group_admin.bind(source)


async def sync_input(event, _sender):
    if _instance is None:
        return False
    return await _instance.password_sync.input(event)


@on_load
async def load():
    global _instance
    candidate = Ninja3(_ctx.get_data_path('ninja3.db'))
    try:
        await candidate.initialize()
    except Exception:
        candidate.close()
        _ctx.log.error(UNAVAILABLE)
        raise
    app = get_app()
    if app and app.hook_manager:
        candidate.group_lifecycle = app.hook_manager.group_lifecycle.subscribe(candidate.on_group_lifecycle, owner='ninja3')
    _instance = candidate
    if app := get_app():
        app.hook_manager.register('group_state_available', group_state_available, owner='ninja3')
        app.hook_manager.register_sensitive_input_handler(NINJA3_SYNC_OPERATION, sync_input, _token=candidate)
    candidate.rotation.start()


@on_unload
async def unload():
    global _instance
    unregister_page('ninja3')
    unregister_route('*', PREFIX + '*')
    if app := get_app():
        app.hook_manager.unregister('group_state_available', group_state_available)
        if _instance is not None:
            app.hook_manager._unregister_sensitive_handlers(_instance)
    if _instance is not None:
        await _instance.rotation.shutdown()
        await _instance.emergency.shutdown()
        await _instance.password_batches.shutdown()
        await _instance.password_tasks.shutdown()
        _instance.close()
        _instance = None


@handler(
    r'^(?:授权(?:管理员)?|撤销(?:管理员)?|拉黑|解除拉黑|确认在群|为什么)(?:\s.*)?$',
    name='忍者必须死3主人命令',
    priority=20,
    block=True,
    event_types=['GROUP_AT_MESSAGE_CREATE', 'GROUP_MESSAGE_CREATE', 'C2C_MESSAGE_CREATE'],
)
async def owner_entry(event, _match):
    if event.event_type == 'GROUP_MESSAGE_CREATE' and not any(
        isinstance(mention, dict) and mention.get('is_you') is True and mention.get('bot') is True for mention in event.mentions
    ):
        return
    if _instance is not None:
        await _instance.owner_command(event, (event.content or '').strip().split(maxsplit=1)[0])


@handler(
    r'^(?:忍3(?:批量(?:改密|确认|任务|取消)|改密|确认|重试|任务|取消|恢复|核验|放弃|紧急模式|退出紧急模式|紧急状态)(?:\s.*)?|忍3(?:本群紧急模式|退出本群紧急模式|本群紧急状态)|账号详情(?:\s+\S.*)?|账号列表|账号\s+\S.*|忍3)$',
    name='忍者必须死3',
    priority=20,
    block=True,
    event_types=['GROUP_AT_MESSAGE_CREATE', 'GROUP_MESSAGE_CREATE', 'C2C_MESSAGE_CREATE'],
)
async def entry(event, _match):
    if _instance is None:
        await event.reply('忍者必须死3 未加载，请联系主人')
        return
    content = (event.content or '').strip()
    group_action = {'忍3本群紧急模式': 'enter', '忍3退出本群紧急模式': 'exit', '忍3本群紧急状态': 'status'}.get(content)
    if group_action:
        await _instance.group_emergency_action(event, group_action)
    elif content.startswith(('忍3紧急模式', '忍3退出紧急模式', '忍3紧急状态')):
        await _instance.emergency_command(event)
    elif content.startswith(('忍3批量', '忍3改密', '忍3确认', '忍3重试', '忍3任务', '忍3取消', '忍3恢复', '忍3核验', '忍3放弃')):
        await _instance.password_command(event)
    elif content.split(maxsplit=1)[0] == '账号详情':
        parts = content.split(maxsplit=1)
        await _instance.account_details.open(event, alias=parts[1] if len(parts) > 1 else None)
    elif content == '账号列表':
        await _instance.query(event)
    elif content == '忍3':
        await _instance.owner_status(event)
    else:
        await _instance.query(event, content.split(maxsplit=1)[1].strip())


@handler(
    r'^(?:忍3同步密码(?:\s+\S.*)?|忍3同步操作 [0-9a-f]{32} (?:ok|no|[1-9][0-9]*))$',
    name='忍3同步密码',
    priority=20,
    block=True,
    event_types=['GROUP_AT_MESSAGE_CREATE', 'GROUP_MESSAGE_CREATE', 'C2C_MESSAGE_CREATE'],
)
async def sync_entry(event, _match):
    if _instance is None:
        return
    if event.is_group and not (event.event_type == 'GROUP_AT_MESSAGE_CREATE' or event.is_at_self):
        return
    command = event.content.strip().split(maxsplit=1)
    if command[0] == '忍3同步密码':
        await _instance.password_sync.open(event, name=command[1] if len(command) == 2 else None)
    else:
        match = CALLBACK.fullmatch('n3:sync:' + command[1].replace(' ', ':', 1))
        if match:
            await _instance.password_sync.action(event, *match.groups())


@interceptor(priority=200)
async def menu_route(event):
    return await _instance.route(event) if _instance is not None else False


# Reserve Ninja3 command words, including shortcuts pending separate integration.
_ALIAS_RESERVED = re.compile(
    r'/?(?:忍3(?:选择|批量(?:改密|确认|任务|取消)|改密|确认|重试|任务|取消|恢复|核验|放弃'
    r'|(?:退出)?(?:本群)?紧急模式|(?:本群)?紧急状态)?'
    r'|菜单|账号列表|账号|管理员菜单|主人菜单|账号详情|改密|修改密码|自动改密|同步密码|改密记录|授权管理|群状态|紧急模式'
    r'|授权(?:管理员)?|撤销(?:管理员)?|拉黑|解除拉黑|确认在群|为什么)(?:\s|$)'
)


@interceptor(fallback=True)
async def alias_route(event):
    if (
        _instance is None
        or event.event_type not in {'GROUP_AT_MESSAGE_CREATE', 'GROUP_MESSAGE_CREATE'}
        or not event.group_id
        or not event.is_at_self
        or event.is_at_other_bot
        or event.is_at_other_user
        or event.is_at_all
        or len(event.mentions) != 1
        or not _instance.plugin_available(event.appid)
    ):
        return False
    name = (event.content or '').strip()
    if not name or _ALIAS_RESERVED.match(name):
        return False
    return await _instance.query(event, name, alias=True)


@handler(r'^n3:', name='忍3菜单回调', event_types=['INTERACTION_CREATE'], priority=30, block=True)
async def menu_callback(event, _match):
    if _instance is not None:
        await _instance.on_interaction(event)
