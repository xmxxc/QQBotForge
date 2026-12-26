"""Check release contents against the last framework commit integrated into personal."""

import subprocess
import sys

SHARED = (
    'core', 'web', 'main.py', 'start.sh', 'start.bat', 'ops', 'config',
    'plugins/system', 'plugins/alone', 'modules/image_hosting',
)
PERSONAL = (
    'personal.toml', 'plugins/ninja3', 'plugins/account_sharing',
    'modules/access_control', 'modules/group_state', 'modules/owner_menu', 'modules/self_qa',
)


def git(*args):
    return subprocess.check_output(['git', *args], text=True).strip()


def check(target, framework='origin/main'):
    if target == 'main':
        business = git('ls-tree', '--name-only', 'HEAD', '--', *PERSONAL)
        if business:
            raise SystemExit(f'main 不能包含自用发行文件或插件\n{business}')
    elif target == 'personal':
        if not git('ls-tree', '--name-only', 'HEAD', '--', 'personal.toml'):
            raise SystemExit('personal 缺少发行配置 personal.toml')
        base = git('merge-base', framework, 'HEAD')
        changed = git('diff', '--name-status', base, 'HEAD', '--', *SHARED)
        if changed:
            raise SystemExit(f'请先把框架改动合入 main，再合并到 personal。框架基线 {base}\n{changed}')
    else:
        raise SystemExit('目标分支必须是 main 或 personal')


if __name__ == '__main__':
    check(*sys.argv[1:])
