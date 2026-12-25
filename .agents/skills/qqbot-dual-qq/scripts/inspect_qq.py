"""Read-only QQ preflight. Never print window titles, messages, drafts or element names."""

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path


class PreflightError(Exception):
    pass


def executable():
    # npm installs a .cmd and a PowerShell shim. Invoke the native binary directly.
    for name in ('agent-desktop.exe', 'agent-desktop.cmd', 'agent-desktop'):
        found = shutil.which(name)
        if found:
            path = Path(found)
            if path.suffix.lower() in {'.cmd', '.ps1'}:
                path = path.parent / 'node_modules/agent-desktop/bin/agent-desktop-win32-x64.exe'
            if path.is_file():
                return path
    raise PreflightError('找不到 agent-desktop，请检查 PATH 或使用 MCP。')


def call(*args):
    result = subprocess.run([executable(), *args], capture_output=True, timeout=20, check=False)
    try:
        reply = json.loads(result.stdout)
    except (ValueError, UnicodeError):
        raise PreflightError('agent-desktop 没有返回有效 JSON。') from None
    if not reply.get('ok') or result.returncode:
        code = reply.get('error', {}).get('code', 'UNKNOWN')
        raise PreflightError(f'{args[0]} 失败，错误码 {code}')
    return reply['data']


def nodes(root):
    yield root
    for child in root.get('children', []):
        yield from nodes(child)


def inspect(root, group):
    shown = []
    for node in nodes(root):
        bounds = node.get('bounds') or {}
        if 'offscreen' not in node.get('states', []) and bounds.get('width', 0) > 0 and bounds.get('height', 0) > 0:
            shown.append(node)
    headers = [n for n in shown if n.get('role') == 'button' and n.get('name') == group]
    editors = [
        n for n in shown
        if n.get('role') == 'group' and 'TypeText' in n.get('available_actions', [])
        and n['bounds']['height'] > 65 and 'disabled' not in n.get('states', [])
    ]
    if len(headers) != 1 or len(editors) != 1:
        return '无法唯一核对群标题和输入框'
    editor = editors[0]
    if editor.get('value') or any(n.get('name') for n in nodes(editor) if n is not editor and n.get('role') == 'statictext'):
        return '有草稿，保留原文'
    return '群标题匹配，未检测到草稿'


def check(group, selected=None):
    status = call('status')
    if not status.get('state_root_privacy', {}).get('ok'):
        raise PreflightError('状态目录隐私检查未通过，请核对 agent-desktop status 的提示。')
    windows = {w['id']: w for w in call('list-windows', '--app', 'QQ')}
    ids = selected if selected is not None else list(windows)
    if len(set(ids)) != 2 or len(ids) != 2 or any(w not in windows for w in ids):
        raise PreflightError(f'需要两个不同的 QQ 窗口。当前候选 {len(windows)} 个，{", ".join(windows) or "未找到窗口"}。')
    ready = True
    for wid in ids:
        data = call('snapshot', '--window-id', wid, '--force-electron-a11y', '--include-bounds', '--max-depth', '55')
        result = inspect(data['tree'], group)
        print(wid, result)
        ready = ready and result == '群标题匹配，未检测到草稿'
    if ready:
        print('请另行核实是两个不同的登录账号，并核对主人与成员身份。')
    return ready


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='只读检查两个 QQ 窗口，不点击、不发消息。')
    parser.add_argument('--group', required=True, help='当前测试群的完整名称')
    parser.add_argument('--windows', nargs=2, help='可选的两个窗口 ID')
    args = parser.parse_args()
    try:
        sys.exit(0 if check(args.group, args.windows) else 1)
    except PreflightError as exc:
        sys.exit(str(exc))
    except (OSError, subprocess.TimeoutExpired, KeyError, TypeError):
        sys.exit('无法核对 QQ 窗口，请重新检查 agent-desktop 状态及版本。')
