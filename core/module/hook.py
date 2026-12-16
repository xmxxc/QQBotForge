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

log = get_logger(FRAMEWORK, 'Hook')


def _make_callback(cb, args, kwargs):
    """创建闭包以固定 loop 变量, 避免 B023 问题"""

    def _wrapper():
        return cb(*args, **kwargs)

    return _wrapper


class HookManager:
    """通用 Hook 管理器 (全局单例, 任意字符串作为 hook 名称)"""

    __slots__ = ('_hooks', '_sorted', 'group_lifecycle', 'connection_status', 'recovery', '_sensitive_handlers')

    def __init__(self):
        self.group_lifecycle = GroupLifecycleManager()
        self.connection_status = ConnectionStatusManager()
        self.recovery = RecoveryManager(self.connection_status, self.group_lifecycle)
        # {name: [(pri, owner, cb, is_coro, token)]}; owner 仅用于展示/日志，token 标识注册它的模块实例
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
        self._hooks[hook_name].append((priority, owner, callback, asyncio.iscoroutinefunction(callback), _token))
        self._sorted.pop(hook_name, None)

    def unregister(self, hook_name, callback):
        """注销单个回调"""
        entries = self._hooks.get(hook_name)
        if not entries:
            return
        self._hooks[hook_name] = [e for e in entries if e[2] is not callback]
        self._sorted.pop(hook_name, None)

    def unregister_owner(self, owner):
        """注销某个 owner 的所有 hook（按展示名匹配，同名的所有注册者都会被移除）"""
        self._unregister_where(lambda e: e[1] == owner)

    def _unregister_token(self, token):
        """注销某个模块实例注册的全部 hook，不影响同展示名的其他实例"""
        self._unregister_where(lambda e: e[4] is token)

    def _unregister_where(self, match):
        for name in list(self._hooks):
            orig = self._hooks[name]
            filtered = [e for e in orig if not match(e)]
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

    async def emit(self, hook_name, *args, **kwargs):
        """广播执行 — 依次调用所有回调, 异常不中断"""
        loop = asyncio.get_running_loop()
        for _, owner, cb, is_coro, _token in self._get_sorted(hook_name):
            try:
                if is_coro:
                    await cb(*args, **kwargs)
                else:
                    await loop.run_in_executor(None, _make_callback(cb, args, kwargs))
            except Exception as e:
                log.warning(f"[{owner}] hook '{hook_name}': {e}")

    async def pipeline(self, hook_name, data):
        """管道执行 — 数据依次流过回调, 返回 None 表示拦截"""
        return (await self.pipeline_with_owner(hook_name, data))[0]

    async def pipeline_with_owner(self, hook_name, data):
        """同 pipeline，另返回拦截者 owner：(data, None) 或 (None, owner)"""
        if data is None:
            return None, None
        loop = asyncio.get_running_loop()
        for _, owner, cb, is_coro, _token in self._get_sorted(hook_name):
            try:
                data = await cb(data) if is_coro else await loop.run_in_executor(None, cb, data)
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
