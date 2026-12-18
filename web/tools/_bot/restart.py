"""机器人重启与受管停机"""

import asyncio
import os
import subprocess
import sys
import threading
from pathlib import Path

from aiohttp import web

from core.application import close_console_window, get_app
from core.base.restart import RESTART_RECOVERY_ENV, stop_child_processes
from core.services.supervision import SUPERVISED_ENV, request_stop

_IS_WINDOWS = sys.platform == 'win32'
_base_dir = ''


def set_context(base_dir: str):
    global _base_dir
    _base_dir = base_dir


_WIN_TEMPLATE = """import os, sys, time, subprocess
def main():
    time.sleep(3)
    main_path = r"{main_py}"
    os.chdir(os.path.dirname(main_path))
    env = os.environ.copy()
    env["{restart_env}"] = "1"
    subprocess.Popen([sys.executable, main_path], creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
                     cwd=os.path.dirname(main_path), env=env)
    time.sleep(1)
    try: os.remove(__file__)
    except OSError: pass
    sys.exit(0)
if __name__ == "__main__":
    main()
"""

_UNIX_TEMPLATE = """import os, sys, time
def main():
    main_path = r"{main_py}"
    time.sleep(1)
    os.chdir(os.path.dirname(main_path))
    try: os.remove(__file__)
    except OSError: pass
    os.environ["{restart_env}"] = "1"
    os.execv(sys.executable, [sys.executable, main_path])
if __name__ == "__main__":
    main()
"""


async def handle_stop(request: web.Request):
    if os.environ.get(SUPERVISED_ENV) != '1' or not _base_dir:
        return web.json_response({'success': False, 'error': '受管停机仅在监督模式下可用'}, status=409)
    try:
        await asyncio.to_thread(request_stop, Path(_base_dir))
    except OSError:
        return web.json_response({'success': False, 'error': '无法登记停机，请检查数据目录权限'}, status=500)
    app = get_app()
    if app is not None:
        app.request_stop()
    return web.json_response({'success': True, 'message': '已登记停机，等待运维重新启动'})


async def handle_restart(request: web.Request):
    # 优雅重启
    try:
        app = get_app()
        if app:
            if not app.request_restart():
                return web.json_response({'success': False, 'error': '应用正在启动、关闭或交接更新，无法重启'}, status=409)
            return web.json_response({'success': True, 'message': '正在重启...'})
    except ImportError:
        pass

    if os.environ.get(SUPERVISED_ENV) == '1':
        return web.json_response({'success': False, 'error': '受管应用尚未就绪'}, status=409)

    # 兜底: 用外部脚本重启
    main_py = os.path.join(_base_dir, 'main.py')
    if not os.path.exists(main_py):
        return web.json_response({'success': False, 'error': 'main.py 不存在'})

    data_dir = os.path.join(_base_dir, 'data')
    os.makedirs(data_dir, exist_ok=True)
    restarter = os.path.join(data_dir, 'bot_restarter.py')

    try:
        stop_child_processes()
        script = (
            _WIN_TEMPLATE.format(main_py=main_py, restart_env=RESTART_RECOVERY_ENV)
            if _IS_WINDOWS
            else _UNIX_TEMPLATE.format(main_py=main_py, restart_env=RESTART_RECOVERY_ENV)
        )

        with open(restarter, 'w', encoding='utf-8') as f:
            f.write(script)

        if _IS_WINDOWS:
            creationflags = subprocess.__dict__.get('CREATE_NO_WINDOW', 0)
            subprocess.Popen([sys.executable, restarter], cwd=_base_dir, creationflags=creationflags)

            def _delayed_exit():
                close_console_window()
                os._exit(0)

            threading.Timer(1, _delayed_exit).start()
        else:
            subprocess.Popen([sys.executable, restarter], cwd=_base_dir, start_new_session=True)
        return web.json_response({'success': True, 'message': '正在重启...'})
    except Exception as e:
        return web.json_response({'success': False, 'error': str(e)})
