"""Validate both distribution trees in a small offline Git repository."""

import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / '.github/scripts/check-branches.py'


def test_extensions_are_additive_and_follow_the_last_merged_framework(tmp_path):
    def git(*args):
        subprocess.run(['git', *args], check=True, cwd=tmp_path, capture_output=True)

    def commit(path, text):
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
        git('add', path)
        git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-m', 'fixture')

    def check(branch, failure=None):
        result = subprocess.run([sys.executable, str(SCRIPT), branch, 'main'], cwd=tmp_path, capture_output=True, text=True)
        if failure:
            assert result.returncode == 1 and failure in result.stderr, result.stderr
        else:
            assert result.returncode == 0, result.stderr

    git('init', '-b', 'main')
    commit('core/runtime.py', 'shared')
    check('main')
    git('checkout', '-b', 'personal')
    commit('plugins/ninja3/main.py', 'business')
    check('main', 'plugins/ninja3')
    check('personal', 'personal.toml')
    commit('personal.toml', '# release')
    check('personal')
    git('checkout', 'main')
    commit('core/runtime.py', 'newer framework')
    git('checkout', 'personal')
    check('personal')
    commit('core/runtime.py', 'local override')
    check('personal', 'core/runtime.py')
    commit('core/runtime.py', 'shared')
    commit('web/api.py', 'personal route')
    check('personal', 'web/api.py')
