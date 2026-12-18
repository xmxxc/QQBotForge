import asyncio
import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import main
from core import application
from core.bot import manager
from plugins.system.app import admin


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != 'posix', reason='requires POSIX signal delivery')
async def test_os_stop_supersedes_scheduled_restart_while_loop_is_blocked(monkeypatch):
    app = application.Application()
    app._stop_event = asyncio.Event()
    cleanup_entered = threading.Event()
    force_finished = threading.Event()
    stopped = asyncio.Event()
    forced_actions = []
    request_stop = app.request_stop

    def observe_stop():
        request_stop()
        stopped.set()

    def exit_process(code):
        forced_actions.append(code)
        force_finished.set()

    def start_watchdog(interval, force):
        def expire():
            if cleanup_entered.wait(3):
                # Raise on this thread so the native handler has completed
                # before the watchdog makes its decision.
                signal.raise_signal(signal.SIGTERM)
                force()

        return SimpleNamespace(start=threading.Thread(target=expire, daemon=True).start, cancel=lambda: None)

    monkeypatch.setattr(app, 'request_stop', observe_stop)
    monkeypatch.setattr(application.threading, 'Timer', start_watchdog)
    monkeypatch.setattr(application, 'shutdown_pool', lambda: None)
    monkeypatch.setattr(application, 'relaunch', lambda **_: forced_actions.append('restart'))
    monkeypatch.setattr(application.os, '_exit', exit_process)

    async def stop_http(timeout):
        cleanup_entered.set()
        # Block the main thread until the actual watchdog has made its decision.
        assert force_finished.wait(3)
        assert not stopped.is_set()

    app._http_server = SimpleNamespace(stop=stop_http)
    with app._signal_handlers:
        app._install_signal_handlers()
        app._trigger_restart()
        await app.shutdown()
        await asyncio.wait_for(stopped.wait(), 3)

    assert forced_actions == [0]
    assert not app.restart_requested


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != 'posix', reason='requires POSIX signal state')
@pytest.mark.parametrize('legacy', [False, True])
async def test_async_start_restores_host_signal_state(monkeypatch, tmp_path, legacy):
    entry = manager.BotManager() if legacy else application.Application()
    app = entry._app if legacy else entry
    monkeypatch.setattr(app, '_base_dir', str(tmp_path))
    monkeypatch.setattr(application, '_app', None)
    monkeypatch.setattr(manager, '_bot_manager_ref', None)

    def config_get(*args):
        return args[2] if len(args) > 2 else None

    monkeypatch.setattr(application, 'cfg', SimpleNamespace(init=MagicMock(), get=config_get, get_bot_configs=list, on_change=MagicMock()))
    monkeypatch.setattr('core.plugin._blacklist.migrate_blacklist_config', lambda: None)
    monkeypatch.setattr('web.tools._updater.handlers.get_updater', lambda _: MagicMock())
    monkeypatch.setattr(application, 'setup_logger', lambda **_: None)
    monkeypatch.setattr(application, '_tune_gc', lambda: None)
    for name, methods in {
        'ModuleManager': ('start_enabled', 'shutdown'),
        'PluginManager': ('load_all',),
        'SharedLogService': ('start', 'shutdown'),
        'DAUService': ('start', 'stop'),
        'StatisticsService': ('start', 'stop'),
        'BotRegistry': ('shutdown',),
        'ConfigWatcherService': (),
        'MediaCleanupService': (),
        'RestartScheduler': (),
        'HealthWatchService': (),
    }.items():
        monkeypatch.setattr(application, name, MagicMock(return_value=MagicMock(**{method: AsyncMock() for method in methods})))

    loop = asyncio.get_running_loop()
    host_reload = asyncio.Event()

    async def stop_http(timeout):
        assert signal.getsignal(signal.SIGTERM) is not host_handler

    def exercise_signals():
        signal.raise_signal(signal.SIGUSR1)

    async def start_http():
        loop.call_soon(exercise_signals)

    async def stop_after_host_reload():
        await asyncio.wait_for(host_reload.wait(), 3)
        signal.raise_signal(signal.SIGTERM)

    server = MagicMock(start=AsyncMock(side_effect=start_http), stop=stop_http)
    monkeypatch.setattr('core.server.http_server.HttpServer', lambda *_: server)
    monkeypatch.setattr(application, 'shutdown_pool', lambda: None)

    def host_handler(signum, frame):
        pass

    loop.add_signal_handler(signal.SIGUSR1, host_reload.set)
    host_fd = signal.set_wakeup_fd(-1)
    signal.set_wakeup_fd(host_fd)
    handlers = {sig: signal.signal(sig, host_handler) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(stop_after_host_reload())
            assert await entry.start() is False
        assert signal.set_wakeup_fd(host_fd) == host_fd
        assert all(signal.getsignal(sig) is host_handler for sig in handlers)
    finally:
        app._signal_handlers.close()
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
        loop.remove_signal_handler(signal.SIGUSR1)


@pytest.mark.skipif(os.name != 'posix', reason='requires POSIX signals and exec')
@pytest.mark.parametrize('os_stop', [False, True])
def test_watchdog_cannot_exit_while_cli_owns_relaunch(monkeypatch, os_stop):
    app = application.Application()
    cleanup_entered = threading.Event()
    watchdog_finished = threading.Event()
    actions = []
    timers = []

    def start_watchdog(interval, force):
        def expire():
            if cleanup_entered.wait(3):
                force()
            watchdog_finished.set()

        thread = threading.Thread(target=expire)
        timers.append(thread)
        return SimpleNamespace(start=thread.start, cancel=thread.join)

    async def start():
        app._stop_event = asyncio.Event()
        app._install_signal_handlers()
        assert app.request_restart()
        await app.shutdown()

    def stop_children():
        actions.append('cleanup')
        cleanup_entered.set()
        assert watchdog_finished.wait(3)
        if os_stop:
            signal.raise_signal(signal.SIGTERM)
        return []

    monkeypatch.setenv('ELAINABOT_ENV', 'test')
    monkeypatch.setattr(app, '_start', start)
    monkeypatch.setattr(application, 'Application', lambda: app)
    monkeypatch.setattr(application, 'shutdown_pool', lambda: None)
    monkeypatch.setattr(application.threading, 'Timer', start_watchdog)
    monkeypatch.setattr(application, 'stop_child_processes', stop_children)
    monkeypatch.setattr(application.os, '_exit', lambda code: actions.append(('exit', code)))
    monkeypatch.setattr(application.os, 'execve', lambda *_: actions.append('exec'))

    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        main.main()
    finally:
        cleanup_entered.set()
        for thread in timers:
            thread.join(timeout=3)

    assert actions == (['cleanup'] if os_stop else ['cleanup', 'exec'])
    assert previous == {sig: signal.getsignal(sig) for sig in previous}
    assert app.restart_requested is not os_stop


@pytest.mark.asyncio
@pytest.mark.parametrize('intent', ['pending', 'ready', 'stop', 'stop_after_request', None])
async def test_chat_restart_notice_depends_on_acceptance(monkeypatch, tmp_path, intent):
    app = application.Application()
    app._stop_event = asyncio.Event()
    if intent in ('pending', 'ready'):
        assert app.begin_update_handoff()
    if intent == 'ready':
        assert app.complete_update_handoff()
    if intent == 'stop':
        app.request_stop()
    notice = tmp_path / 'restart_status.json'
    reply = AsyncMock()
    event = SimpleNamespace(user_id='owner', message_id='message', appid='bot', is_group=False)
    monkeypatch.setattr(application, 'get_app', lambda: app)
    monkeypatch.setattr(admin, '_RESTART_STATUS_FILE', notice)
    monkeypatch.setattr(admin, 'reply', reply)

    await admin.restart_bot(event, None)

    if intent in ('pending', 'ready', 'stop'):
        assert '无法重启' in reply.await_args.args[1]
        assert not notice.exists()
        assert not app.restart_requested
        return

    assert app.restart_requested
    if intent == 'stop_after_request':
        app.request_stop()

    async def stop_http(timeout):
        if intent == 'stop_after_request':
            assert '无法重启' in reply.await_args.args[1]
            assert not notice.exists()
        else:
            assert '正在重启' in reply.await_args.args[1]
            assert json.loads(notice.read_text())['message_id'] == 'message'

    monkeypatch.setattr(application, 'shutdown_pool', lambda: None)
    app._http_server = SimpleNamespace(stop=stop_http)
    with app._signal_handlers:
        await app.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize('replaced', [False, True])
async def test_chat_stop_during_notice_write_discards_only_its_own_notice(monkeypatch, tmp_path, replaced):
    app = application.Application()
    app._stop_event = asyncio.Event()
    notice = tmp_path / 'restart_status.json'
    reply = AsyncMock()
    event = SimpleNamespace(user_id='owner', message_id='message', appid='bot', is_group=False)
    write_started = asyncio.Event()
    resume_write = threading.Event()
    loop = asyncio.get_running_loop()
    save_json = admin.save_json
    replacement = {'message_id': 'another-request', 'completed': False}

    def blocked_save(path, data):
        loop.call_soon_threadsafe(write_started.set)
        assert resume_write.wait(3)
        save_json(path, data)
        if replaced:
            save_json(path, replacement)

    monkeypatch.setattr(application, 'get_app', lambda: app)
    monkeypatch.setattr(application, 'shutdown_pool', lambda: None)
    monkeypatch.setattr(admin, '_RESTART_STATUS_FILE', notice)
    monkeypatch.setattr(admin, 'reply', reply)
    monkeypatch.setattr(admin, 'save_json', blocked_save)

    await admin.restart_bot(event, None)
    with app._signal_handlers:
        shutdown = asyncio.create_task(app.shutdown())
        try:
            await asyncio.wait_for(write_started.wait(), 3)
            app.request_stop()
        finally:
            resume_write.set()
            await shutdown

    reply.assert_awaited_once()
    assert '无法重启' in reply.await_args.args[1]
    if replaced:
        assert json.loads(notice.read_text()) == replacement
    else:
        assert not notice.exists()


@pytest.mark.skipif(os.name != 'posix', reason='requires POSIX signals and exec')
@pytest.mark.parametrize('sig', ['SIGTERM', 'SIGINT'])
@pytest.mark.parametrize('force', [False, True])
def test_os_stop_after_last_check_prevents_replacement(sig, force):
    script = textwrap.dedent(f'''\
        import os
        import signal
        import sys
        import threading
        from core import application

        real_exec = os.execve

        def dump_and_replace(executable, argv, env):
            print("replacement boundary", flush=True)
            signal.raise_signal(signal.{sig})
            real_exec(executable, [sys.executable, '-c', 'print("business")'], env)

        signal.signal(signal.{sig}, lambda *_: None)
        application.os.execve = dump_and_replace
        def replace():
            application.relaunch(should_restart=lambda: True, force={force!r})

        if {force!r}:
            thread = threading.Thread(target=replace)
            thread.start()
            thread.join()
        else:
            replace()
        ''')
    completed = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True, timeout=10)
    assert completed.returncode == -getattr(signal, sig)
    assert 'replacement boundary' in completed.stdout
    assert 'business' not in completed.stdout

@pytest.mark.asyncio
@pytest.mark.parametrize('stop', [False, True])
async def test_chat_ack_timeout_invalidates_late_write(monkeypatch, tmp_path, stop):
    app = application.Application()
    app._stop_event = asyncio.Event()
    notice = tmp_path / 'restart_status.json'
    event = SimpleNamespace(user_id='owner', message_id='message', appid='bot', is_group=False)
    write_started = asyncio.Event()
    cleanup_finished = asyncio.Event()
    resume_write = threading.Event()
    loop = asyncio.get_running_loop()
    save_json = admin.save_json
    discard = admin._discard_restart_status
    deadlines = []
    wait_for = asyncio.wait_for

    async def controlled_wait_for(awaitable, timeout):
        if deadlines:
            return await wait_for(awaitable, timeout)
        assert timeout == 3
        async with asyncio.timeout(None) as deadline:
            deadlines.append(deadline)
            return await awaitable

    def blocked_save(path, data):
        loop.call_soon_threadsafe(write_started.set)
        assert resume_write.wait(3)
        save_json(path, data)

    def observe_discard(data):
        discard(data)
        loop.call_soon_threadsafe(cleanup_finished.set)

    reply = AsyncMock()
    monkeypatch.setattr(application, 'get_app', lambda: app)
    monkeypatch.setattr(application, 'shutdown_pool', lambda: None)
    monkeypatch.setattr(admin, '_RESTART_STATUS_FILE', notice)
    monkeypatch.setattr(admin, 'reply', reply)
    monkeypatch.setattr(admin, 'save_json', blocked_save)
    monkeypatch.setattr(admin, '_discard_restart_status', observe_discard)
    monkeypatch.setattr(application.asyncio, 'wait_for', controlled_wait_for)

    await admin.restart_bot(event, None)
    with app._signal_handlers:
        shutdown = asyncio.create_task(app.shutdown())
        try:
            await wait_for(write_started.wait(), 3)
            if stop:
                app.request_stop()
            deadlines[0].reschedule(loop.time())
            await wait_for(shutdown, 3)
        finally:
            resume_write.set()
        await wait_for(cleanup_finished.wait(), 3)

    reply.assert_not_awaited()
    assert not notice.exists()
    assert app._restart_notice_token is None
    assert app.restart_requested is not stop

@pytest.mark.parametrize('stop_during_child_cleanup', [False, True])
@pytest.mark.parametrize('notice_token', [None, 'notice'])
def test_standalone_windows_restart(monkeypatch, stop_during_child_cleanup, notice_token):
    app = application.Application()
    app._stop_event = asyncio.Event()
    popen = MagicMock()
    exit_process = MagicMock()
    close_console = MagicMock()

    def stop_children():
        if stop_during_child_cleanup:
            app.request_stop()
        return []

    monkeypatch.setattr(application, 'sys', SimpleNamespace(platform='win32', executable='python.exe', argv=['main.py']))
    monkeypatch.setattr(application.subprocess, 'CREATE_NEW_CONSOLE', 16, raising=False)
    monkeypatch.setattr(application.subprocess, 'Popen', popen)
    monkeypatch.setattr(application, 'stop_child_processes', stop_children)
    monkeypatch.setattr(application, 'close_console_window', close_console)
    monkeypatch.setattr(application.os, '_exit', exit_process)

    monkeypatch.setenv(application.RESTART_NOTICE_ENV, 'stale')
    acknowledge = AsyncMock(return_value=notice_token) if notice_token else None
    assert app.request_restart(before_shutdown=acknowledge)
    assert app._stop_event.is_set()
    monkeypatch.setattr(application, 'shutdown_pool', lambda: None)
    with app._signal_handlers:
        asyncio.run(app.shutdown())
        app._finish_process_exit()

    if stop_during_child_cleanup:
        popen.assert_not_called()
        close_console.assert_not_called()
        exit_process.assert_not_called()
    else:
        popen.assert_called_once()
        args, kwargs = popen.call_args
        assert args == (['python.exe', 'main.py'],)
        assert kwargs['creationflags'] == 16
        assert kwargs['env'][application.RESTART_RECOVERY_ENV] == '1'
        assert kwargs['env'].get(application.RESTART_NOTICE_ENV) == notice_token
        close_console.assert_called_once()
        exit_process.assert_called_once_with(0)


@pytest.mark.skipif(os.name != 'posix', reason='requires POSIX signals and exec')
def test_watchdog_replaces_process_when_cleanup_stalls():
    script = textwrap.dedent('''\
        import asyncio
        import os
        import sys
        import threading
        from types import SimpleNamespace
        from unittest.mock import patch
        from core import application

        app = application.Application()
        cleanup_entered = threading.Event()
        stuck = threading.Event()
        original_pid = os.getpid()
        replacement = (
            "import os; "
            f"assert os.getpid() == {original_pid}; "
            "assert os.environ['ELAINABOT_RESTART_RECOVERY'] == '1'; "
            "assert os.environ['ELAINABOT_RESTART_NOTICE'] == 'notice'; "
            "print('replacement ran')"
        )
        real_exec = os.execve

        def replace(executable, argv, env):
            assert threading.current_thread() is not threading.main_thread()
            real_exec(executable, [executable, '-c', replacement], env)

        def watchdog_timer(interval, force):
            def expire():
                if cleanup_entered.wait(3):
                    force()

            thread = threading.Thread(target=expire, daemon=True)
            return SimpleNamespace(start=thread.start, cancel=lambda: None)

        async def stop_http(timeout):
            print('cleanup stalled', flush=True)
            cleanup_entered.set()
            stuck.wait()

        async def acknowledge():
            return 'notice'

        async def start():
            app._stop_event = asyncio.Event()
            app._install_signal_handlers()
            assert app.request_restart(before_shutdown=acknowledge)
            app._http_server = SimpleNamespace(stop=stop_http)
            await app.shutdown()

        with (
            patch.object(app, '_start', start),
            patch.object(application.threading, 'Timer', watchdog_timer),
            patch.object(application, 'stop_child_processes', return_value=[]),
            patch.object(application.os, 'execve', replace),
        ):
            app.run()
        ''')
    completed = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True, timeout=10)
    assert completed.returncode == 0, completed.stderr
    assert 'cleanup stalled\nreplacement ran' in completed.stdout


@pytest.mark.parametrize('token', [None, 'different', 'expected'])
def test_only_actual_chat_replacement_consumes_notice(monkeypatch, tmp_path, token):
    notice = tmp_path / 'restart_status.json'
    monkeypatch.setattr(admin, '_RESTART_STATUS_FILE', notice)
    admin.save_json(notice, {'completed': False, 'token': 'expected'})

    if token == 'expected':
        assert admin._take_restart_status(token) == {'completed': True, 'token': 'expected'}
        assert admin._take_restart_status(token) is None
    else:
        assert admin._take_restart_status(token) is None
        assert not notice.exists()
