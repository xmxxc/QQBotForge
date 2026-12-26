#!/usr/bin/env python
"""ElainaBot 入口"""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import pathlib
import sys

_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
sys.dont_write_bytecode = True

# 加载 .env
_env = os.path.join(_ROOT, '.env')
if os.path.isfile(_env):
    with contextlib.suppress(ImportError):
        from dotenv import load_dotenv

        load_dotenv(_env, override=False)


def _migrate_deprecated_files(root):
    """每版清单只迁移一次，只清理与已知版本内容一致的文件。"""
    root = pathlib.Path(root).resolve()
    manifest = root / 'web' / 'deprecated_files.json'
    marker = root / 'data' / 'migrations' / 'deprecated-files-v3'
    logger = logging.getLogger('ElainaBot.migration')
    try:
        if marker.exists() or not manifest.is_file():
            return
        entries = json.loads(manifest.read_text(encoding='utf-8'))
        if not isinstance(entries, dict):
            raise ValueError('预期文件路径与 SHA-256 对照表')
        for name, value in entries.items():
            hashes = value if isinstance(value, list) else [value]
            if not hashes or not all(isinstance(d, str) and len(d) == 64 for d in hashes):
                raise ValueError(f'无效的文件 SHA-256 清单: {name}')
            entries[name] = hashes
        marker.parent.mkdir(parents=True, exist_ok=True)
    except (OSError, ValueError) as exc:
        logger.warning('跳过废弃文件迁移 %s: %s', manifest, exc)
        return

    complete = True
    for name, expected in entries.items():
        path = root / name
        try:
            if path.resolve() != path or not path.is_relative_to(root) or not path.is_file():
                continue
            content = path.read_bytes().replace(b'\r\n', b'\n')
            if hashlib.sha256(content).hexdigest() in expected:
                path.unlink()
        except FileNotFoundError:
            continue
        except (OSError, RuntimeError, ValueError) as exc:
            complete = False
            logger.warning('保留废弃文件 %s: %s', path, exc)
    if complete:
        try:
            marker.touch()
        except OSError as exc:
            logger.warning('无法记录废弃文件迁移结果 %s: %s', marker, exc)


def _is_debugger() -> bool:
    """检测是否从调试器启动 (VSCode / PyCharm 等)"""
    if sys.gettrace() is not None:
        return True
    # VSCode debugpy 环境变量
    if os.environ.get('DEBUGPY_SESSION') or os.environ.get('DEBUGPY_PROCESS_SPAWN_TIMEOUT'):
        return True
    # PyCharm pydevd 环境变量
    is_debugger = os.environ.get('PYDEVD_USE_FRAME_EVAL') or os.environ.get('PYCHARM_HOSTED')
    return bool(is_debugger)


def _resolve_env() -> str:
    """解析运行环境: dev / prod"""
    env = os.environ.get('ELAINABOT_ENV', '').strip().lower()
    if env in ('dev', 'development', 'test'):
        return 'dev'
    if env in ('prod', 'production'):
        return 'prod'
    # 未显式设置时, 从调试器启动默认 dev, 否则 prod
    return 'dev' if _is_debugger() else 'prod'


def main():
    _env = _resolve_env()

    if _env == 'prod':
        _migrate_deprecated_files(_ROOT)

    if sys.platform == 'win32':
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    from core.application import Application

    Application().run()


if __name__ == '__main__':
    main()
