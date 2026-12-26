"""Hook 系统 — emit(广播) / pipeline(管道)"""

import asyncio
from collections import defaultdict
from inspect import iscoroutinefunction

from core.base.logger import FRAMEWORK, get_logger
from core.base.sensitive import protect_message
from core.message.sensitive import valid_operation
from core.module.connection_status import ConnectionStatusManager
from core.module.group_lifecycle import GroupLifecycleManager
from core.module.recovery import RecoveryManager
from core.plugin.bot_scope import current_allowed_bots, current_plugin_scope, use_plugin_scope

log = get_logger(FRAMEWORK, 'Hook')


def _hook_bot_ids(data, appid=None):
    event = data.get('event') if isinstance(data, dict) else data
    sender = data.get('appid') if isinstance(data, dict) else None
    return {str(value) for value in (appid, sender, getattr(event, 'appid', None)) if value is not None}


class HookManager:
    """通用 Hook 管理器 (全局单例, 任意字符串作为 hook 名称)"""

    __slots__ = ('_hooks', '_sorted', 'group_lifecycle', 'connection_status', 'recovery', '_sensitive_handlers')

    def __init__(self):
        self.group_lifecycle = GroupLifecycleManager()
        self.connection_status = ConnectionStatusManager()
        self.recovery = RecoveryManager(self.connection_status, self.group_lifecycle)
        # {name: [(pri, owner, cb, is_coro, plugin_scope, token)]}; owner 仅用于展示/日志，token 标识注册它的模块实例
        self._hooks = defaultdict(list)
        self._sorted = {}
        self._sensitive_handlers = {}

    def register_sensitive_input_handler(self, operation, callback, *, _token):
        if not valid_operation(operation) or not iscoroutinefunction(callback):
            raise ValueError('敏感输入处理需要有效的操作标识和异步回调')
        if operation in self._sensitive_handlers:
            raise ValueError('敏感输入操作已有处理器')
        self._sensitive_handlers[operation] = (callback, _token)

    def _unregister_sensitive_handlers(self, token):
        for operation, (_, owner) in tuple(self._sensitive_handlers.items()):
            if owner is token:
                del self._sensitive_handlers[operation]

    async def dispatch_sensitive_input(self, operation, event, sender):
        entry = self._sensitive_handlers.get(operation)
        if entry is None:
            return 'unavailable'
        try:
            with protect_message(str(event.user_id or '')):
                return 'success' if await entry[0](event, sender) is True else 'rejected'
        except Exception:
            return 'failure'

    def register(self, hook_name, callback, *, owner='unknown', priority=100, _token=None):
        """注册 hook 回调 (priority 越小越先执行)"""
        self._hooks[hook_name].append((priority, owner, callback, asyncio.iscoroutinefunction(callback), current_plugin_scope(), _token))
        self._sorted.pop(hook_name, None)

    def unregister(self, hook_name, callback):
        """注销单个回调"""
        entries = self._hooks.get(hook_name)
        if not entries:
            return
        self._hooks[hook_name] = [e for e in entries if e[2] is not callback]
        self._sorted.pop(hook_name, None)

    def unregister_owner(self, owner):
        """注销某个 owner 的所有 hook"""
        self._remove_hooks(lambda entry: entry[1] == owner)

    def _unregister_token(self, token):
        self._remove_hooks(lambda entry: entry[5] is token)

    def unregister_module(self, owner):
        """停用模块时保留同名插件注册的回调。"""
        self._remove_hooks(lambda entry: entry[1] == owner and entry[4] is None)

    def unregister_plugin(self, owns):
        """按插件注册时的身份注销，避免误删同名模块的回调。"""
        self._remove_hooks(lambda entry: owns(entry[4]))
        for manager in (self.group_lifecycle, self.connection_status):
            for subscription in tuple(manager._subscriptions.values()):
                if owns(subscription._plugin_scope):
                    subscription._close('unloaded')

    def _remove_hooks(self, matches):
        for name in list(self._hooks):
            orig = self._hooks[name]
            filtered = [e for e in orig if not matches(e)]
            if len(filtered) == len(orig):
                continue
            self._sorted.pop(name, None)
            if filtered:
                self._hooks[name] = filtered
            else:
                del self._hooks[name]

    def _get_sorted(self, hook_name):
        cached = self._sorted.get(hook_name)
        if cached is not None:
            return cached
        result = sorted(self._hooks.get(hook_name, []), key=lambda x: x[0])
        self._sorted[hook_name] = result
        return result

    def _active_hooks(self, hook_name):
        for _, owner, cb, is_coro, scope, _token in self._get_sorted(hook_name):
            if scope is not None:
                manager, name, file_name = scope
                if manager.is_callback_disabled(name, cb, file_name):
                    continue
            yield owner, cb, is_coro, scope

    async def emit(self, hook_name, *args, **kwargs):
        """广播执行 — 依次调用所有回调, 异常不中断"""
        appids = _hook_bot_ids(args[0] if args else kwargs.get('data', kwargs), kwargs.get('appid'))
        for owner, cb, is_coro, scope in self._active_hooks(hook_name):
            try:
                with use_plugin_scope(scope):
                    allowed = current_allowed_bots()
                    if allowed is not None and not appids.issubset(allowed):
                        continue
                    if is_coro:
                        await cb(*args, **kwargs)
                    else:
                        await asyncio.to_thread(cb, *args, **kwargs)
            except Exception as e:
                log.warning(f"[{owner}] hook '{hook_name}': {e}")

    async def pipeline(self, hook_name, data):
        """管道执行 — 数据依次流过回调, 返回 None 表示拦截"""
        return (await self.pipeline_with_owner(hook_name, data))[0]

    async def pipeline_with_owner(self, hook_name, data):
        """同 pipeline，另返回拦截者 owner：(data, None) 或 (None, owner)"""
        if data is None:
            return None, None
        appids = _hook_bot_ids(data)
        for owner, cb, is_coro, scope in self._active_hooks(hook_name):
            try:
                with use_plugin_scope(scope):
                    allowed = current_allowed_bots()
                    # 上游钩子可以替换事件，原始来源和当前数据都必须可见。
                    if allowed is not None and not (appids | _hook_bot_ids(data)).issubset(allowed):
                        continue
                    data = await cb(data) if is_coro else await asyncio.to_thread(cb, data)
                    if data is None:
                        return None, owner
            except Exception as e:
                log.warning(f"[{owner}] hook '{hook_name}': {e}")
        return data, None

    def has(self, hook_name):
        """是否有回调注册"""
        return bool(self._hooks.get(hook_name))

    def list_hooks(self):
        """列出所有已注册 hook"""
        return {name: [{'owner': e[1], 'priority': e[0]} for e in self._get_sorted(name)] for name, entries in self._hooks.items() if entries}

    def clear(self):
        self._hooks.clear()
        self._sensitive_handlers.clear()
        self._sorted.clear()


_instance = None


def get_hook_manager():
    """获取全局 HookManager"""
    global _instance
    try:
        from core.application import get_app

        app = get_app()
        if app is not None:
            return app.hook_manager
    except ImportError:
        pass
    if _instance is None:
        _instance = HookManager()
    return _instance


def reset_hook_manager():
    global _instance
    _instance = HookManager()
    return _instance
