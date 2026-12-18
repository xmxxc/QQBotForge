"""Application — 顶层编排, 组合所有子系统"""

import asyncio
import contextlib
import gc
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
from collections.abc import Awaitable, Callable
from enum import Enum, auto

from core.base.config import cfg
from core.base.logger import SYSTEM, get_logger
from core.base.logger import setup as setup_logger
from core.base.restart import RESTART_NOTICE_ENV, RESTART_RECOVERY_ENV, stop_child_processes
from core.bot.event import EventHandlerMixin
from core.bot.registry import BotRegistry
from core.message.silk import shutdown_pool
from core.module.hook import HookManager
from core.module.manager import ModuleManager
from core.plugin.manager import PluginManager
from core.server.http_server import HttpServer
from core.services.config_watcher import ConfigWatcherService
from core.services.health_watch import HealthWatchService
from core.services.media_cleanup import MediaCleanupService
from core.services.scheduler import RestartScheduler
from core.storage.dau import DAUService
from core.storage.log import SharedLogService
from core.storage.statistics import StatisticsService

log = get_logger(SYSTEM, '启动器')


def _tune_gc():
    """冻结启动对象并限制单次循环 GC 的扫描规模。"""
    gc.collect()
    gc.freeze()  # 启动期对象 (模块/类/插件) 移出 GC 扫描集, 大幅缩短每次回收耗时
    # 高峰期会快速产生 Future/Event 等循环引用。取中间阈值，降低长暂停，
    # 同时避免过低阈值造成 GC 过于频繁、推高常态 CPU。
    gc.set_threshold(10000, 15, 15)
    log.info(f'GC 已调优: freeze {gc.get_freeze_count()} 个启动期对象, 阈值 {gc.get_threshold()}')


def _tune_rlimit():
    """提升 fd 软上限至硬上限: 默认 1024 在消息高峰 (连接池+临时文件) 下极易耗尽, 触发 Errno 24"""
    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft < hard:
            resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
            log.info(f'fd 上限已提升: {soft} -> {hard}')
    except (ImportError, ValueError, OSError):
        pass  # Windows / 无权限


def _tune_malloc():
    """调优 glibc malloc: 限制 arena, 降低碎片 (进程级)"""
    try:
        import ctypes

        libc = ctypes.CDLL('libc.so.6')
        libc.mallopt(-8, 2)  # M_ARENA_MAX: 2
        libc.mallopt(-1, 128 * 1024)  # M_TRIM_THRESHOLD: 128KB
        log.info('glibc malloc 已调优 (arena_max=2, trim=128K)')
    except Exception:
        pass  # Windows / musl


_tune_malloc()
_tune_rlimit()

# 全局应用实例 (由 start() 设置)
_app: 'Application | None' = None


def get_app() -> 'Application | None':
    """获取当前运行的 Application 实例 (线程安全)"""
    return _app


def close_console_window():
    """关闭当前 Windows 控制台窗口。"""
    import ctypes

    hwnd = ctypes.windll.kernel32.GetConsoleWindow()
    if hwnd:
        ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)


_STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)


def relaunch(*, should_restart: Callable[[], bool], notice_token: str | None = None, force: bool = False) -> bool:
    """Replace the process, returning true if a Windows successor was started."""
    worker = threading.current_thread() is not threading.main_thread()
    if worker and sys.platform != 'win32' and not force:
        return False
    children = stop_child_processes()
    if children and not force:
        log.info(f'重启前已停止子进程: {children}')
    env = os.environ.copy()
    env[RESTART_RECOVERY_ENV] = '1'
    env.pop(RESTART_NOTICE_ENV, None)
    if notice_token is not None:
        env[RESTART_NOTICE_ENV] = notice_token

    if sys.platform == 'win32':
        if not should_restart():
            return False
        subprocess.Popen([sys.executable] + sys.argv, creationflags=subprocess.CREATE_NEW_CONSOLE, env=env)
        with contextlib.suppress(Exception):
            close_console_window()
        return True

    # Default dispositions apply to all threads and survive exec. A stop
    # delivered after the final check terminates the old or replacement PID.
    # The final check still catches signals handled before arming the defaults.
    with contextlib.ExitStack() as restore:
        if worker:
            # The watchdog owns an irreversible exit. Python restricts
            # signal.signal to the main thread, so use native dispositions.
            import ctypes

            set_signal = ctypes.CDLL(None).signal
            set_signal.argtypes = (ctypes.c_int, ctypes.c_void_p)
            set_signal.restype = ctypes.c_void_p
            for sig in _STOP_SIGNALS:
                if set_signal(sig, signal.SIG_DFL) == ctypes.c_void_p(-1).value:
                    raise OSError(f'Cannot arm default disposition for {sig.name}')
        else:
            for sig in _STOP_SIGNALS:
                previous = signal.signal(sig, signal.SIG_DFL)
                restore.callback(signal.signal, sig, previous)
        if hasattr(signal, 'pthread_sigmask'):
            previous_mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, _STOP_SIGNALS)
            if not worker:
                restore.callback(signal.pthread_sigmask, signal.SIG_SETMASK, previous_mask)
        if should_restart():
            os.execve(sys.executable, [sys.executable] + sys.argv, env)
    return False


class _ExitIntent(Enum):
    RESTART = auto()
    STOP = auto()
    UPDATE_PENDING = auto()
    UPDATE_HANDOFF = auto()


class Application(EventHandlerMixin):
    """ElainaBot 应用入口 — 组合 BotRegistry, Plugin/Module Manager, 服务"""

    def __init__(self):
        super().__init__()
        self._base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

        # 核心组件
        self._bot_registry = None
        self._plugin_manager: PluginManager | None = None
        self._module_manager: ModuleManager | None = None
        self._hook_manager = HookManager()
        self._shared_log: SharedLogService | None = None
        self._dau_service: DAUService | None = None
        self._statistics_service = None
        self._http_server: HttpServer | None = None

        # 服务
        self._config_watcher: ConfigWatcherService | None = None
        self._media_cleanup: MediaCleanupService | None = None
        self._auto_update = None  # compatibility slot; scheduled updates are removed
        self._restart_scheduler: RestartScheduler | None = None
        self._health_watch: HealthWatchService | None = None

        # 状态
        self._web_log_cb: Callable[[str, dict], None] | None = None
        self._log_base = ''
        self._media_dir = ''
        self._stop_event: asyncio.Event | None = None
        self._exit_intent: _ExitIntent | None = None
        self._before_restart: Callable[[], Awaitable[str | None]] | None = None
        self._signal_handlers = contextlib.ExitStack()
        self._signal_reader: socket.socket | None = None
        self._signal_lock = threading.Lock()
        self._stop_signal: bool = False
        self._process_exit_lock = threading.Lock()
        self._process_exit_claimed = False
        self._embedded = False
        self._restart_notice_token: str | None = None

        # 日志回调 (替代模块级全局列表)
        self._error_callbacks: list[Callable[[dict], None]] = []
        self._framework_callbacks: list[Callable[[dict], None]] = []

        self._init_event_state()

    # ===== 属性 =====

    @property
    def dau_service(self):
        return self._dau_service

    @property
    def statistics_service(self):
        return self._statistics_service

    @property
    def module_manager(self):
        return self._module_manager

    @property
    def web_app(self):
        """aiohttp.web.Application 实例"""
        return self._http_server.app if self._http_server else None

    @property
    def _app(self):
        return self.web_app

    @property
    def router(self):
        app = self.web_app
        return app.router if app else None

    @property
    def plugin_manager(self):
        return self._plugin_manager

    @property
    def _bots(self):
        return self._bot_registry.bots if self._bot_registry is not None else {}

    def get_bot(self, appid):
        return self._bot_registry.get(appid) if self._bot_registry is not None else None

    async def display_member(self, appid, member_id):
        """读取成员显示名；显示名不参与身份或权限判断。"""
        from core.display import display_member_for_bot

        return await display_member_for_bot(self.get_bot(appid), member_id)

    async def display_group(self, appid, group_id):
        """读取群显示名；本地缺失时按需补查群资料。"""
        from core.display import display_group_for_bot

        return await display_group_for_bot(self.get_bot(appid), group_id)

    def _path(self, *parts):
        return os.path.join(self._base_dir, *parts)

    # Lifecycle requests are serialized on the application event loop. Pending
    # OS stop signals are ingested explicitly via drain_stop_signals() so the
    # pure state queries below never touch the signal channel on their own.

    def drain_stop_signals(self) -> bool:
        """把唤醒套接字中未消费的停机信号字节读入锁存状态, 返回是否已锁存停机。

        仅在进程自持唤醒套接字 (run 路径) 时有效。调用方在做出退出决定前必须先
        调用一次, 让纯状态查询能反映事件循环无法运行回调期间送达的停机信号。
        """
        with self._signal_lock:
            reader = self._signal_reader
            if not self._stop_signal and reader is not None:
                with contextlib.suppress(OSError):
                    pending = reader.recv(4096)
                    if signal.SIGTERM in pending or signal.SIGINT in pending:
                        self._stop_signal = True
            return self._stop_signal

    @property
    def restart_requested(self) -> bool:
        """纯状态查询: 已请求普通重启且尚未锁存停机信号。"""
        return self._exit_intent is _ExitIntent.RESTART and not self._stop_signal

    def poll_restart_request(self) -> bool:
        """摄入未决停机信号后, 判断普通重启是否仍应继续。"""
        self.drain_stop_signals()
        return self.restart_requested

    def request_restart(self, *, before_shutdown: Callable[[], Awaitable[str | None]] | None = None) -> bool:
        """Request restart, optionally acknowledging it and returning a notice token before closing transports."""
        if self._stop_event is None or self.drain_stop_signals() or self._exit_intent not in (None, _ExitIntent.RESTART):
            return False
        if not self._embedded and sys.platform != 'win32' and threading.current_thread() is not threading.main_thread():
            return False
        if before_shutdown is not None and self._exit_intent is not None:
            return False
        if before_shutdown is not None:
            self._before_restart = before_shutdown
        self._exit_intent = _ExitIntent.RESTART
        self._stop_event.set()
        return True

    def request_stop(self) -> None:
        """Stop this application and override a pending ordinary restart."""
        self._exit_intent = _ExitIntent.STOP
        if self._stop_event is not None:
            self._stop_event.set()

    @property
    def can_begin_update_handoff(self) -> bool:
        """纯状态查询: 应用运行中、无退出意图且未锁存停机信号。"""
        return self._stop_event is not None and self._exit_intent is None and not self._stop_signal

    def poll_handoff_available(self) -> bool:
        """摄入未决停机信号后, 判断更新交接是否仍可预约。"""
        self.drain_stop_signals()
        return self.can_begin_update_handoff

    def begin_update_handoff(self) -> bool:
        """Reserve exit ownership before changing the checkout."""
        if not self.poll_handoff_available():
            return False
        self._exit_intent = _ExitIntent.UPDATE_PENDING
        return True

    def cancel_update_handoff(self) -> None:
        """Release the reservation after a failed handoff and successful recovery."""
        if self._exit_intent is _ExitIntent.UPDATE_PENDING:
            self._exit_intent = None

    def complete_update_handoff(self) -> bool:
        """Exit so the ready updater supervisor can start the new process."""
        if self._stop_event is None or self._exit_intent is not _ExitIntent.UPDATE_PENDING or self.drain_stop_signals():
            return False
        self._exit_intent = _ExitIntent.UPDATE_HANDOFF
        self._stop_event.set()
        return True

    # ===== 启动 =====

    def run(self) -> None:
        with self._signal_handlers:
            if threading.current_thread() is threading.main_thread():
                # The runner temporarily installs its own SIGINT handler.
                self._signal_handlers.callback(signal.signal, signal.SIGINT, signal.getsignal(signal.SIGINT))
            try:
                asyncio.run(self._start())
            except KeyboardInterrupt:
                self.request_stop()
            self._finish_process_exit()

    async def start(self):
        """Run inside the caller's event loop and restore its signal state on return."""
        with self._signal_handlers:
            self._embedded = True
            return await self._start()

    async def _start(self):
        global _app
        _app = self

        try:
            from core.bot import manager as _bot_manager_module

            _bot_manager_module._bot_manager_ref = self
        except ImportError:
            pass

        # 1) 初始化配置
        cfg.init(self._path('config'))

        from core.plugin._blacklist import migrate_blacklist_config

        migrate_blacklist_config()

        fw_name = cfg.get('settings', 'web.framework_name', 'ElainaBot')
        log_level_str = cfg.get('settings', 'logging.level', 'INFO').upper()
        log_level = getattr(logging, log_level_str, logging.INFO)
        setup_logger(framework_name=fw_name, level=log_level)
        log.info(f'{"=" * 5} {fw_name} 启动中 {"=" * 5}')
        log.info(f'日志等级: {log_level_str}')

        bot_configs = cfg.get_bot_configs()
        valid_bots = [b for b in bot_configs if b.get('appid') and b.get('secret')]
        enabled_bots = [b for b in valid_bots if b.get('enabled', True)]
        disabled_bots = [b for b in valid_bots if not b.get('enabled', True)]
        if not valid_bots:
            log.warning('未配置有效的机器人, 仅启动 Web 面板')
            # 输出诊断信息: 哪个 bot 配置缺失了哪些字段
            for b in bot_configs:
                missing = []
                if not b.get('appid'):
                    missing.append('appid')
                if not b.get('secret'):
                    missing.append('secret (请通过 Web 面板配置)')
                if missing:
                    log.warning(f'  bot 配置不完整: {b.get("appid", "?")} — 缺失 {", ".join(missing)}')
        for b in disabled_bots:
            log.info(f'机器人 {b.get("appid", "?")} 已关闭, 跳过启动')

        # 2) HTTP 应用
        from core.server.http_server import HttpServer

        self._http_server = HttpServer(self, self._base_dir)
        self._http_server.init_app()

        # 3) Module 管理器
        self._module_manager = ModuleManager(self._path('modules'), self._hook_manager)
        self._module_manager.discover()
        await self._module_manager.start_enabled()

        # 4) Plugin 管理器
        self._plugin_manager = PluginManager(self._path('plugins'))
        await self._plugin_manager.load_all()
        self._plugin_manager.start_watcher()

        # 5) 日志服务
        log_base = self._path('data', cfg.get('settings', 'logging.dir', 'log'))
        log_cfg = cfg.get('settings', 'logging') or {}
        self._shared_log = SharedLogService(
            base_dir=log_base,
            wal_mode=log_cfg.get('wal_mode', True),
            insert_interval=log_cfg.get('insert_interval', 2),
            retention_days=log_cfg.get('retention_days', 5),
        )
        await self._shared_log.start()

        self._log_base = log_base
        self._media_dir = self._path('data', 'media')
        os.makedirs(self._media_dir, exist_ok=True)

        # 6) Bot 注册表
        self._bot_registry = BotRegistry(
            log_base=log_base,
            on_event=self._on_event,
            on_event_received=self._prepare_event,
            connection_status=self._hook_manager.connection_status,
            push_web_log=self._push_web_log,
            media_dir=self._media_dir,
        )
        self._bot_registry._loop = asyncio.get_running_loop()
        if enabled_bots:
            await self._bot_registry.start_all()

        cfg.on_change('bot', self._bot_registry.on_config_change)

        # 7) DAU 统计
        self._dau_service = DAUService(log_base)
        await self._dau_service.start()

        # 7b) 累加统计 (用户/群, 每日定时聚合到 statistics.db)
        stats_hour = cfg.get('settings', 'statistics.schedule_hour', 4)
        stats_minute = cfg.get('settings', 'statistics.schedule_minute', 0)
        self._statistics_service = StatisticsService(log_base, stats_hour, stats_minute)
        await self._statistics_service.start()

        # 8) 挂载 Web 面板 (bot_registry 就绪后, 才能正确绑定 sender 回调)
        self._http_server.mount_web_panel()

        # 9) HTTP 服务器
        await self._http_server.start()

        # 10) 后台服务
        self._config_watcher = ConfigWatcherService(interval=5.0)
        self._media_cleanup = MediaCleanupService(media_dir=self._media_dir, max_age_days=3, interval=3600)
        self._restart_scheduler = RestartScheduler(on_restart=self._trigger_restart)
        self._health_watch = HealthWatchService(self)

        for svc in (self._config_watcher, self._media_cleanup, self._restart_scheduler, self._health_watch):
            svc.start()

        try:
            from web.tools._updater.handlers import get_updater

            get_updater(self._base_dir).schedule_startup_recovery(self)
        except Exception:
            log.debug('更新启动恢复未启用', exc_info=True)

        _tune_gc()

        msg = f'✅ 启动完成: {len(self._bot_registry)} 个机器人, {self._plugin_manager.handler_count} 个命令处理器'
        log.info(msg)
        self._push_web_log('framework', {'source': '启动器', 'content': msg})

        self._stop_event = asyncio.Event()
        self._install_signal_handlers()
        try:
            await self._stop_event.wait()
        except (KeyboardInterrupt, asyncio.CancelledError):
            self.request_stop()
        finally:
            await self.shutdown()
        return self.poll_restart_request()

    def _install_signal_handlers(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        if self._embedded:
            self._install_embedded_signal_handlers()
        else:
            self._install_wakeup_signal_handlers()

    def _install_embedded_signal_handlers(self) -> None:
        """在宿主事件循环上仅登记 SIGTERM/SIGINT, 不动进程级唤醒描述符。

        嵌入运行时宿主可能已注册其它信号 (如 SIGUSR1 热重载) 或自己的唤醒描述符;
        这里只按信号替换 SIGTERM/SIGINT 的 Python 处理器, 退出时还原, 保留宿主其余
        信号的投递。
        """
        loop = asyncio.get_running_loop()

        def stop(signum):
            log.info(f'收到 {signal.Signals(signum).name} 信号, 触发优雅关闭')
            self.request_stop()

        def handle(signum, frame):
            self._stop_signal = True
            loop.call_soon_threadsafe(stop, signum)

        for sig in _STOP_SIGNALS:
            previous = signal.signal(sig, handle)
            self._signal_handlers.callback(signal.signal, sig, previous)

    def _install_wakeup_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()

        def stop(signum):
            log.info(f'收到 {signal.Signals(signum).name} 信号, 触发优雅关闭')
            self.request_stop()

        def handle(signum, frame):
            self._stop_signal = True
            if not loop.is_closed():
                loop.call_soon_threadsafe(stop, signum)

        # CPython writes to this socket from its native signal handler, even
        # when the main thread cannot run a Python handler or loop callback.
        reader, writer = socket.socketpair()
        self._signal_handlers.enter_context(reader)
        self._signal_handlers.enter_context(writer)
        reader.setblocking(False)
        writer.setblocking(False)
        self._signal_reader = reader
        self._signal_handlers.callback(setattr, self, '_signal_reader', None)
        old_fd = signal.set_wakeup_fd(writer.fileno(), warn_on_full_buffer=False)
        self._signal_handlers.callback(signal.set_wakeup_fd, old_fd)
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous = signal.signal(sig, handle)
            self._signal_handlers.callback(signal.signal, sig, previous)

        if os.name == 'posix':
            def remove_reader():
                if not loop.is_closed():
                    loop.remove_reader(reader)

            def wake_for_stop():
                if self.drain_stop_signals():
                    remove_reader()
                    self.request_stop()

            loop.add_reader(reader, wake_for_stop)
            self._signal_handlers.callback(remove_reader)

    def _finish_process_exit(self, *, force: bool = False) -> None:
        # A watchdog arriving during normal relaunch must leave it in charge.
        # The main thread waits for a winning watchdog before restoring signals.
        if not self._process_exit_lock.acquire(blocking=not force):
            return
        try:
            if self._process_exit_claimed:
                return
            self._process_exit_claimed = True
            launched = False
            try:
                if self.poll_restart_request():
                    launched = relaunch(
                        should_restart=self.poll_restart_request, notice_token=self._restart_notice_token, force=force,
                    )
            finally:
                if force or launched:
                    os._exit(0)
        finally:
            self._process_exit_lock.release()

    def _disarm_watchdog(self) -> None:
        with self._process_exit_lock:
            self._process_exit_claimed = True

    # ===== 关闭 =====

    async def shutdown(self):
        log.info('正在关闭...')

        # If standalone cleanup stalls, the watchdog completes the pending exit.
        if not self._embedded:
            watchdog = threading.Timer(10, lambda: self._finish_process_exit(force=True))
            watchdog.daemon = True
            self._signal_handlers.callback(self._disarm_watchdog)
            self._signal_handlers.callback(watchdog.cancel)
            watchdog.start()

        if self._before_restart is not None:
            try:
                self._restart_notice_token = await asyncio.wait_for(self._before_restart(), timeout=3)
            except Exception:
                log.warning('发送重启通知失败', exc_info=True)

        if self._plugin_manager:
            self._plugin_manager.stop_watcher()

        # 停止后台服务
        for svc in (self._config_watcher, self._media_cleanup, self._restart_scheduler, self._health_watch):
            if svc:
                svc.stop()

        # 先关 HTTP 服务器尽早释放监听端口, 避免重启后新进程绑定失败
        if self._http_server:
            await self._http_server.stop(timeout=5)

        # 按依赖顺序关闭; 用户追踪队列 (含群成员写入) 必须在日志服务关闭前排空
        cleanup = [
            self._drain_track_queue(),
            self._dau_service and self._dau_service.stop(),
            self._statistics_service and self._statistics_service.stop(),
            self._bot_registry.shutdown() if self._bot_registry is not None else None,
            self._module_manager and self._module_manager.shutdown(),
            self._shared_log and self._shared_log.shutdown(),
        ]
        for coro in cleanup:
            if coro:
                try:
                    await asyncio.wait_for(coro, timeout=3)
                except TimeoutError:
                    log.warning(f'关闭超时(3s), 跳过: {coro}')

        shutdown_pool()

        log.info('已关闭')

    async def _drain_track_queue(self):
        """退出前把用户追踪队列处理完 (最多 2 秒), 避免丢掉未落库的成员事件。"""
        queue = self._track_queue
        if queue is None:
            return
        workers = list(getattr(self, '_track_workers', ()))
        drainer = getattr(self, '_track_drainer', None)
        deadline = asyncio.get_running_loop().time() + 2
        try:
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise TimeoutError
                if drainer is not None and not drainer.done():
                    await asyncio.wait_for(asyncio.shield(drainer), timeout=remaining)
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise TimeoutError
                await asyncio.wait_for(queue.join(), timeout=remaining)
                if not getattr(self, '_track_pending', None) and queue.empty():
                    break
        except TimeoutError:
            log.warning(f'用户追踪队列未排空 (剩余 {queue.qsize()} 项), 退出时丢弃')
        for worker in workers:
            worker.cancel()
        if drainer is not None:
            drainer.cancel()
        pending = [*workers]
        if drainer is not None:
            pending.append(drainer)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    # ===== Webhook / Health (桥接到 manager 兼容) =====

    async def _handle_webhook(self, request):
        """桥接: 委托给 WebhookHandler"""
        from core.server.webhook import WebhookHandler

        handler = WebhookHandler(
            bot_registry=self._bot_registry,
            on_event=self._on_event,
            on_event_received=self._prepare_event,
        )
        return await handler.handle(request)

    async def _handle_health(self, request):
        from aiohttp import web

        return web.json_response(
            {
                'status': 'ok',
                'bots': len(self._bot_registry) if self._bot_registry is not None else 0,
                'plugins': self._plugin_manager.handler_count if self._plugin_manager else 0,
            }
        )

    # ===== 辅助 =====

    def _push_web_log(self, log_type: str, entry: dict):
        if self._web_log_cb:
            with contextlib.suppress(Exception):
                self._web_log_cb(log_type, entry)

    def _trigger_restart(self):
        if self.request_restart():
            self._push_web_log('framework', {'content': '⏰ 定时重启触发'})

    @property
    def bot_registry(self):
        return self._bot_registry

    @property
    def hook_manager(self):
        return self._hook_manager

    # ===== 日志回调 =====

    def on_error(self, callback):
        """注册错误回调"""
        self._error_callbacks.append(callback)

    def on_framework_log(self, callback):
        """注册框架日志回调"""
        self._framework_callbacks.append(callback)

    def _fire_error_callbacks(self, data):
        for cb in self._error_callbacks:
            with contextlib.suppress(Exception):
                cb(data)

    def _fire_framework_callbacks(self, data):
        for cb in self._framework_callbacks:
            with contextlib.suppress(Exception):
                cb(data)
