"""监督切片真实子进程生命周期与更新交接验收 (Issue #207)。

真实监督器进程、真实子进程、真实信号与真实更新器事务状态（``data/update_pending.json``、
``data/update.lock``、``web.tools._updater.supervisor``）。不含 QQ/游戏接口、账号或生产
systemd 服务；全部在隔离临时目录内完成。
"""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from core.services.supervision import ProcessIdentity, main, process_running

ROOT = Path(__file__).absolute().parents[1]


def _write_settings(tmp_path, retry_delay=5, window=60, max_starts=5):
    (tmp_path / 'config').mkdir(parents=True, exist_ok=True)
    (tmp_path / 'config' / 'settings.yaml').write_text(
        'supervision:\n'
        '  enabled: true\n'
        f'  retry_delay: {retry_delay}\n'
        f'  window: {window}\n'
        f'  max_starts: {max_starts}\n',
        encoding='utf-8',
    )


def _write_pending(tmp_path, **state):
    pending = tmp_path / 'data' / 'update_pending.json'
    pending.parent.mkdir(parents=True, exist_ok=True)
    pending.write_text(json.dumps(state), encoding='utf-8')


def _crash_child_script(tmp_path):
    script = tmp_path / 'crash.py'
    launches = tmp_path / 'launches.txt'
    script.write_text(
        'import os, sys\n'
        f'with open({str(launches)!r}, "a") as f:\n'
        '    f.write(str(os.getpid()) + "\\n")\n'
        'sys.exit(1)\n',
        encoding='utf-8',
    )
    return script, launches


def _stay_child_script(tmp_path):
    script = tmp_path / 'stay.py'
    launches = tmp_path / 'launches.txt'
    script.write_text(
        'import os, time\n'
        f'with open({str(launches)!r}, "a") as f:\n'
        '    f.write(str(os.getpid()) + "\\n")\n'
        'while True:\n'
        '    time.sleep(1)\n',
        encoding='utf-8',
    )
    return script, launches


def _launch_count(launches):
    if not launches.is_file():
        return 0
    return len(launches.read_text(encoding='utf-8').strip().splitlines())


def _launched_pid(launches):
    lines = launches.read_text(encoding='utf-8').strip().splitlines()
    return int(lines[-1]) if lines else None


def _running(pid):
    if pid is None:
        return False
    try:
        return psutil.Process(pid).is_running() and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _wait_for(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


def _stop_process(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _spawn_supervisor(tmp_path, child_script):
    return subprocess.Popen(
        [sys.executable, '-m', 'core.services.supervision', str(tmp_path), '--', sys.executable, str(child_script)],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _state(tmp_path):
    state_file = tmp_path / 'data' / 'supervision.json'
    if not state_file.is_file():
        return {}
    return json.loads(state_file.read_text(encoding='utf-8'))


def _live_target():
    proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], start_new_session=True)
    identity = ProcessIdentity(pid=proc.pid, created=psutil.Process(proc.pid).create_time(), pgid=os.getpgid(proc.pid))
    return proc, identity


# ==================== 开机 / 关机 ====================


@pytest.mark.slow
def test_boot_fresh_start_spawns_child(tmp_path):
    _write_settings(tmp_path)
    script, launches = _stay_child_script(tmp_path)
    proc = _spawn_supervisor(tmp_path, script)
    try:
        assert _wait_for(lambda: _launch_count(launches) == 1, 10), '监督器未在限时内启动子进程'
        time.sleep(0.5)
        assert _launch_count(launches) == 1  # 仍在运行，未崩溃重拉
    finally:
        _stop_process(proc)


@pytest.mark.slow
def test_shutdown_sigterm_stops_child_and_persists_stop(tmp_path):
    _write_settings(tmp_path)
    script, launches = _stay_child_script(tmp_path)
    proc = _spawn_supervisor(tmp_path, script)
    try:
        assert _wait_for(lambda: _launch_count(launches) == 1, 10)
        child_pid = _launched_pid(launches)
        proc.terminate()  # 服务停止 / 关机：SIGTERM
        assert proc.wait(timeout=10) == 0, '监督器应以退出码 0 干净退出'
        assert _wait_for(lambda: not _running(child_pid), 5), '子进程未被停止'
        assert _state(tmp_path)['stop_requested'] is True  # 停机意图落盘
        time.sleep(1)
        assert _launch_count(launches) == 1  # 无意外拉起
    finally:
        _stop_process(proc)


# ==================== 明确停机 / 启动 ====================


@pytest.mark.slow
def test_explicit_stop_keeps_supervisor_then_start_restarts(tmp_path):
    _write_settings(tmp_path)
    script, launches = _stay_child_script(tmp_path)
    proc = _spawn_supervisor(tmp_path, script)
    try:
        assert _wait_for(lambda: _launch_count(launches) == 1, 10)
        first_pid = _launched_pid(launches)

        assert main(['stop', str(tmp_path)]) == 0
        assert _wait_for(lambda: not _running(first_pid), 10), 'stop 未停止子进程'
        time.sleep(1)
        assert _launch_count(launches) == 1  # 无意外拉起
        assert proc.poll() is None, 'stop 后监督器应保持运行，等待明确启动'

        assert main(['start', str(tmp_path)]) == 0
        assert _wait_for(lambda: _launch_count(launches) == 2, 10), 'start 未重新拉起子进程'
    finally:
        _stop_process(proc)


@pytest.mark.slow
def test_stop_during_retry_cancels_pending_restart(tmp_path):
    _write_settings(tmp_path, retry_delay=5)
    script, launches = _crash_child_script(tmp_path)
    proc = _spawn_supervisor(tmp_path, script)
    try:
        assert _wait_for(lambda: _launch_count(launches) == 1, 10)
        # 第一次失败后处于 5 秒重试等待，期间登记明确停机。
        assert main(['stop', str(tmp_path)]) == 0
        time.sleep(6)  # 超过重试等待窗口
        assert _launch_count(launches) == 1, '待执行重试未被停机意图取消'
    finally:
        _stop_process(proc)


@pytest.mark.slow
def test_repeated_stop_survives_supervisor_kill_before_acknowledgement(tmp_path):
    _write_settings(tmp_path, retry_delay=2)
    script, launches = _crash_child_script(tmp_path)
    proc = _spawn_supervisor(tmp_path, script)
    try:
        assert _wait_for(lambda: _launch_count(launches) == 1 and _state(tmp_path).get('child') is None, 5)
        proc.send_signal(signal.SIGSTOP)
        assert _wait_for(lambda: psutil.Process(proc.pid).status() == psutil.STATUS_STOPPED, 5)
        assert main(['stop', str(tmp_path)]) == 0
        assert main(['stop', str(tmp_path)]) == 0
    finally:
        proc.kill()
        proc.wait(timeout=5)

    proc = _spawn_supervisor(tmp_path, script)
    try:
        assert _wait_for(lambda: _state(tmp_path).get('supervisor_pid') == proc.pid, 5)
        assert _state(tmp_path)['stop_requested'] is True
        assert _launch_count(launches) == 1
        assert main(['start', str(tmp_path)]) == 0
        assert _wait_for(lambda: _launch_count(launches) == 2, 5)
    finally:
        _stop_process(proc)


# ==================== 更新交接（真实事务状态） ====================


def _adopted(tmp_path, identity):
    return _state(tmp_path).get('child') == identity.as_dict()


@pytest.mark.slow
@pytest.mark.parametrize('status', ['confirmed', 'rolled_back'])
def test_handoff_adopts_live_target_without_second_instance(tmp_path, status):
    _write_settings(tmp_path, retry_delay=0.5)
    script, launches = _stay_child_script(tmp_path)
    target_proc, target = _live_target()
    _write_pending(tmp_path, status=status, transaction='t', target_process=target.as_dict())
    proc = _spawn_supervisor(tmp_path, script)
    try:
        assert _wait_for(lambda: _adopted(tmp_path, target), 10)
        assert _launch_count(launches) == 0
        assert target_proc.poll() is None
        target_proc.kill()
        target_proc.wait(timeout=5)
        assert _wait_for(lambda: _launch_count(launches) == 1, 5)
        assert _running(_launched_pid(launches))
    finally:
        _stop_process(proc)
        _stop_process(target_proc)


@pytest.mark.parametrize('status', ['awaiting_ws', 'rolling_back', 'confirmed', 'rolled_back'])
def test_durable_stop_terminates_registered_handoff_target(tmp_path, status):
    _write_settings(tmp_path, retry_delay=0.1)
    script, launches = _stay_child_script(tmp_path)
    target_proc, target = _live_target()
    try:
        _write_pending(tmp_path, status=status, transaction='t', target_process=target.as_dict())
        assert main(['stop', str(tmp_path)]) == 0
        proc = _spawn_supervisor(tmp_path, script)
        try:
            target_proc.wait(timeout=5)
            assert main(['stop', str(tmp_path)]) == 0
            assert _state(tmp_path)['stop_requested']
            assert _launch_count(launches) == 0
        finally:
            _stop_process(proc)
    finally:
        _stop_process(target_proc)


@pytest.mark.slow
def test_handoff_holds_off_while_active_transaction_lock_held(tmp_path):
    _write_settings(tmp_path)
    script, launches = _crash_child_script(tmp_path)
    _write_pending(tmp_path, status='awaiting_ws', transaction='t', old_sha='0' * 40, target_sha='1' * 40)
    holder_code = (
        'import sys, time\n'
        'from pathlib import Path\n'
        'from web.tools._updater import supervisor as s\n'
        'root = Path(sys.argv[1])\n'
        'fd = s.acquire_deploy_lock(root)\n'
        'assert fd is not None\n'
        '(root / "data" / "lock-held").touch()\n'
        'while not (root / "data" / "release").exists():\n'
        '    time.sleep(0.01)\n'
    )
    holder = subprocess.Popen([sys.executable, '-c', holder_code, str(tmp_path)], stderr=subprocess.PIPE, text=True)
    try:
        assert _wait_for(lambda: (tmp_path / 'data' / 'lock-held').is_file(), 5)
        proc = _spawn_supervisor(tmp_path, script)
        try:
            assert _wait_for(lambda: _state(tmp_path).get('supervisor_pid') == proc.pid, 5)
            time.sleep(0.5)
            assert _launch_count(launches) == 0, '活跃交接期间监督器拉起了竞争实例'
            _write_pending(tmp_path, status='rolled_back', transaction='t')
            (tmp_path / 'data' / 'release').touch()
            assert holder.wait(timeout=5) == 0
            assert _wait_for(lambda: _launch_count(launches) == 1, 5)
        finally:
            _stop_process(proc)
    finally:
        _stop_process(holder)


# ==================== 框架钩子：回滚后记录重启实例身份 ====================


def _git(cwd, *args):
    return subprocess.check_output(['git', '-C', str(cwd), *args], text=True).strip()


@pytest.mark.parametrize('rollback', [False, True])
@pytest.mark.parametrize('stop_after_registration', [False, True])
def test_handoff_stop_fences_target_exec(tmp_path, monkeypatch, rollback, stop_after_registration):
    from web.tools._updater import supervisor

    monkeypatch.setenv('ELAINABOT_SUPERVISED', '1')
    _write_pending(
        tmp_path,
        transaction='t',
        status='rolled_back' if rollback else 'awaiting_ws',
        phase='starting_target',
    )
    original_write = supervisor._write

    def write_and_stop(path, state):
        original_write(path, state)
        if path.name == 'update_pending.json':
            assert main(['stop', str(tmp_path)]) == 0

    def unexpected_exec(*args):
        pytest.fail('已登记停机，仍执行了候选或回滚的程序')

    monkeypatch.setattr(supervisor.os, 'execvpe', unexpected_exec)
    if stop_after_registration:
        monkeypatch.setattr(supervisor, '_write', write_and_stop)
    else:
        assert main(['stop', str(tmp_path)]) == 0

    # The wrapper owns this FD after recording its identity. On a fenced
    # early return the real wrapper process exits and releases it.
    with (tmp_path / 'lock').open('w') as lock:
        fd = os.dup(lock.fileno()) if rollback else None
        try:
            assert supervisor.run_target(tmp_path, 't', ['unused'], rollback_lock=fd) == 0
        finally:
            if fd is not None and not stop_after_registration:
                os.close(fd)
    assert bool(supervisor.read_state(tmp_path).get('target_process')) is stop_after_registration


def test_supervise_update_rollback_records_restarted_identity(tmp_path):
    from web.tools._updater.supervisor import read_state

    root = tmp_path / 'deploy'
    root.mkdir()
    _git(root, 'init', '-q')
    _git(root, 'config', 'user.name', 'Test')
    _git(root, 'config', 'user.email', 'test@example.com')
    shas = []
    for i in range(2):
        (root / 'code.txt').write_text(str(i))
        _git(root, 'add', '.')
        _git(root, 'commit', '-qm', str(i))
        shas.append(_git(root, 'rev-parse', 'HEAD'))
    _git(root, 'checkout', '-q', '--detach', shas[1])
    data = root / 'data'
    data.mkdir()
    (data / 'update_pending.json').write_text(
        json.dumps(dict(transaction='first', status='awaiting_restart', old_sha=shas[0], target_sha=shas[1], backup_path='data/backup/first'))
    )
    candidate = tmp_path / 'candidate.py'
    candidate.write_text(
        'import json, pathlib, subprocess, time\n'
        'p = pathlib.Path("data/update_pending.json")\n'
        's = json.loads(p.read_text())\n'
        'head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()\n'
        'if head == s["old_sha"]:\n'
        '    pathlib.Path("data/restarted").touch()\n'
        '    while True:\n'
        '        time.sleep(1)\n'
        'raise SystemExit(2)\n',
        encoding='utf-8',
    )
    worker = subprocess.Popen(
        [sys.executable, '-c', 'import sys; from web.tools._updater.supervisor import supervise_update; '
         f'sys.exit(supervise_update({str(root)!r}, [sys.executable, {str(candidate)!r}], "first", timeout=0.3))'],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        assert _wait_for(lambda: (data / 'restarted').is_file(), 15), '回滚后未重启原版本'
        state = read_state(root)
        assert state['status'] == 'rolled_back'
        assert state.get('target_process'), '回滚后重启实例身份未记录'
        identity = ProcessIdentity.from_dict(state['target_process'])
        assert process_running(identity), '记录的重启实例已不在运行，无法被监督器接管'
    finally:
        _stop_process(worker)
        state = read_state(root)
        if state.get('target_process'):
            with __import__('contextlib').suppress(KeyError, TypeError, ValueError):
                identity = ProcessIdentity.from_dict(state['target_process'])
                if process_running(identity):
                    __import__('os').killpg(identity.pgid, 9)
