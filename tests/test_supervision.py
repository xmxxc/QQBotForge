"""监督切片测试：纯策略、身份跟踪、更新器协调与真实子进程验收 (Issue #207)。"""

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest
from aiohttp.test_utils import make_mocked_request

from core.services.supervision import (
    CONTROL_FILE,
    STOP_FILE,
    SUPERVISED_ENV,
    PolicyConfig,
    ProcessIdentity,
    SupervisionController,
    SupervisionPolicy,
    UpdaterCoordinator,
    main,
    process_running,
)
from web.tools._updater import supervisor as update_supervisor

ROOT = Path(__file__).absolute().parents[1]


# ==================== 纯策略 ====================


def _clock(start=1000.0):
    state = {'now': start}

    def clock():
        return state['now']

    clock.state = state
    return clock


def test_policy_first_start_allowed_and_counted():
    clock = _clock()
    policy = SupervisionPolicy(PolicyConfig(retry_delay=5, window=60, max_starts=5), clock=clock)
    assert policy.can_start() == (True, '')
    policy.record_start()
    assert policy.starts_in_window() == 1


def test_policy_retry_waits_five_seconds():
    clock = _clock()
    policy = SupervisionPolicy(PolicyConfig(retry_delay=5, window=60, max_starts=5), clock=clock)
    policy.record_start()
    assert policy.on_failure() == ('retry', 5.0)


def test_policy_fail_locks_at_max_starts():
    clock = _clock()
    policy = SupervisionPolicy(PolicyConfig(retry_delay=5, window=60, max_starts=3), clock=clock)
    for _ in range(3):
        policy.record_start()
        clock.state['now'] += 1
    assert policy.on_failure() == ('fail_lock', None)
    assert policy.failed is True
    assert policy.can_start() == (False, '连续启动失败已闭锁，需手动复位')


def test_policy_fail_lock_persists_past_window():
    clock = _clock()
    policy = SupervisionPolicy(PolicyConfig(retry_delay=5, window=60, max_starts=3), clock=clock)
    for _ in range(3):
        policy.record_start()
        clock.state['now'] += 1
    policy.on_failure()
    clock.state['now'] += 120  # 窗口早已过去
    assert policy.starts_in_window() == 0
    ok, _ = policy.can_start()
    assert ok is False  # 仍闭锁，不因窗口过去而自行重启


def test_policy_reset_clears_fail_lock_and_window():
    clock = _clock()
    policy = SupervisionPolicy(PolicyConfig(retry_delay=5, window=60, max_starts=3), clock=clock)
    for _ in range(3):
        policy.record_start()
        clock.state['now'] += 1
    policy.on_failure()
    policy.reset()
    assert policy.failed is False
    assert policy.can_start() == (True, '')


def test_policy_stop_blocks_start_until_explicit():
    policy = SupervisionPolicy(PolicyConfig(retry_delay=5, window=60, max_starts=5), clock=_clock())
    policy.request_stop()
    assert policy.can_start() == (False, '停机意图已登记，需明确启动')
    policy.clear_stop()
    assert policy.can_start() == (True, '')


def test_policy_window_rolls_off_old_starts():
    clock = _clock()
    policy = SupervisionPolicy(PolicyConfig(retry_delay=5, window=60, max_starts=5), clock=clock)
    policy.record_start(1000.0)
    policy.record_start(1050.0)
    clock.state['now'] = 1061.0  # 1000 滚出窗口，1050 仍在
    assert policy.starts_in_window() == 1


# ==================== 身份跟踪 ====================


def test_identity_roundtrip():
    identity = ProcessIdentity(pid=42, created=1234.5, pgid=42)
    assert ProcessIdentity.from_dict(identity.as_dict()) == identity


def test_process_running_false_for_unknown_pid():
    assert process_running(ProcessIdentity(pid=2**30, created=0.0, pgid=2**30)) is False


# ==================== 更新器协调 ====================


class _FakeUpdaterModule:
    def __init__(self, state, lock_held):
        self._state = state
        self._lock_held = lock_held
        self.recovered = False

    def read_state(self, root):
        return dict(self._state) if self._state else {}

    def platform_supported(self):
        return True

    def deploy_lock_held(self, root):
        return self._lock_held

    def acquire_deploy_lock(self, root):
        return None if self._lock_held else update_supervisor.acquire_deploy_lock(root)

    def take_over(self, root):
        self.recovered = True
        return {'status': 'rolled_back'}


def _coordinator(tmp_path, state, lock_held, monkeypatch):
    coordinator = UpdaterCoordinator(tmp_path)
    module = _FakeUpdaterModule(state, lock_held)
    monkeypatch.setattr(coordinator, '_updater', lambda: module)
    if state is not None:
        pending = tmp_path / 'data' / 'update_pending.json'
        pending.parent.mkdir(parents=True, exist_ok=True)
        pending.write_text(json.dumps(state), encoding='utf-8')
    return coordinator


def test_coordinator_holds_off_during_active_handoff(tmp_path, monkeypatch):
    coordinator = _coordinator(tmp_path, {'status': 'awaiting_ws', 'transaction': 'abc'}, True, monkeypatch)
    assert coordinator.hold_off()[0] is True


def test_coordinator_recovers_abandoned_transaction_without_lock(tmp_path, monkeypatch):
    coordinator = _coordinator(tmp_path, {'status': 'awaiting_ws', 'transaction': 'abc'}, False, monkeypatch)
    assert coordinator.hold_off() == (False, '')
    assert coordinator._updater().recovered


def test_coordinator_defers_terminal_state_until_lock_is_released(tmp_path, monkeypatch):
    coordinator = _coordinator(tmp_path, {'status': 'confirmed', 'transaction': 'abc'}, True, monkeypatch)
    assert coordinator.hold_off()[0] is True
    coordinator._updater()._lock_held = False
    assert coordinator.hold_off() == (False, '')


def test_coordinator_holds_off_when_transaction_unreadable(tmp_path, monkeypatch):
    coordinator = _coordinator(tmp_path, None, False, monkeypatch)
    # 事务文件存在但内容不可读：保守让位，需人工检查，而非盲目拉起。
    pending = tmp_path / 'data' / 'update_pending.json'
    pending.parent.mkdir(parents=True, exist_ok=True)
    pending.write_text('{not-json', encoding='utf-8')
    hold, reason = coordinator.hold_off()
    assert hold is True
    assert '不可读' in reason


def test_coordinator_no_transaction_means_no_hold_off(tmp_path, monkeypatch):
    coordinator = _coordinator(tmp_path, None, False, monkeypatch)
    assert coordinator.transaction_state() == (False, None)
    assert coordinator.hold_off() == (False, '')


def test_coordinator_adopts_confirmed_target(tmp_path, monkeypatch):
    identity = ProcessIdentity(pid=os.getpid(), created=psutil.Process().create_time(), pgid=os.getpgrp())
    coordinator = _coordinator(tmp_path, {'status': 'confirmed', 'target_process': identity.as_dict()}, True, monkeypatch)
    assert coordinator.adopt_target() == identity


def test_coordinator_adopts_rolled_back_target(tmp_path, monkeypatch):
    identity = ProcessIdentity(pid=os.getpid(), created=psutil.Process().create_time(), pgid=os.getpgrp())
    coordinator = _coordinator(tmp_path, {'status': 'rolled_back', 'target_process': identity.as_dict()}, False, monkeypatch)
    assert coordinator.adopt_target() == identity


def test_coordinator_no_adopt_for_missing_identity(tmp_path, monkeypatch):
    coordinator = _coordinator(tmp_path, {'status': 'confirmed'}, True, monkeypatch)
    assert coordinator.adopt_target() is None


def test_coordinator_no_adopt_for_mismatched_process_identity(tmp_path, monkeypatch):
    identity = ProcessIdentity(pid=os.getpid(), created=psutil.Process().create_time() + 0.001, pgid=os.getpgrp())
    coordinator = _coordinator(tmp_path, {'status': 'confirmed', 'target_process': identity.as_dict()}, False, monkeypatch)
    assert coordinator.adopt_target() is None


# ==================== 控制器（注入时间与进程） ====================


class FakeChild:
    def __init__(self, pid, code):
        self.pid = pid
        self._code = code
        self.terminated = False
        self.killed = False

    def poll(self):
        return self._code

    def terminate(self):
        self.terminated = True
        self._code = -15

    def kill(self):
        self.killed = True
        self._code = -9


def _controller(tmp_path, config, *, on_spawn=None, budget=30.0):
    clock = _clock()
    state = {'spawns': [], 'controller': None}

    def spawn():
        pid = 100 + len(state['spawns'])
        state['spawns'].append(pid)
        if on_spawn:
            on_spawn(state['controller'], pid, clock.state['now'])
        return FakeChild(pid, 1)

    def sleep(seconds):
        clock.state['now'] += seconds
        if clock.state['now'] >= 1000.0 + budget and state['controller'] is not None:
            state['controller']._quit_requested = True

    def identity(child):
        return ProcessIdentity(pid=child.pid, created=float(child.pid), pgid=child.pid)

    controller = SupervisionController(
        tmp_path,
        ['python', 'child.py'],
        config=config,
        clock=clock,
        sleep=sleep,
        spawn=spawn,
        identity_of_child=identity,
        poll=lambda child: child.poll(),
        terminate=lambda child: child.terminate(),
        kill=lambda child: child.kill(),
    )
    state['controller'] = controller
    return controller, clock, state


def test_start_window_resets_after_boot_but_failure_latch_persists(tmp_path, monkeypatch):
    monkeypatch.setattr(psutil, 'boot_time', lambda: 10.0)
    controller, _, _ = _controller(tmp_path, PolicyConfig(max_starts=1))
    controller.policy.record_start()
    controller.policy.on_failure()
    controller._save_state()

    same_boot, _, _ = _controller(tmp_path, PolicyConfig(max_starts=1))
    same_boot._load_state()
    assert same_boot.policy.starts_in_window() == 1

    monkeypatch.setattr(psutil, 'boot_time', lambda: 20.0)
    next_boot, _, _ = _controller(tmp_path, PolicyConfig(max_starts=1))
    next_boot._load_state()
    assert next_boot.policy.starts_in_window() == 0
    assert next_boot.policy.failed


def test_failed_update_before_checkout_does_not_block_start(tmp_path):
    controller, _, state = _controller(tmp_path, PolicyConfig(max_starts=1))
    pending = controller.coordinator.pending_path
    pending.parent.mkdir(parents=True)
    pending.write_text(json.dumps({'status': 'failed', 'phase': 'checking_out'}), encoding='utf-8')
    controller.run()
    assert len(state['spawns']) == 1


@pytest.mark.parametrize('limit', [1, 2])
def test_recovered_child_crash_respects_delay_and_latch(tmp_path, monkeypatch, limit):
    timestamps = []
    controller, _, _ = _controller(
        tmp_path,
        PolicyConfig(max_starts=limit),
        on_spawn=lambda _ctrl, _pid, now: timestamps.append(now),
        budget=65,
    )
    controller.policy.record_start()
    controller._state.child = ProcessIdentity(pid=42, created=42.0, pgid=42).as_dict()
    controller._save_state()
    running = iter([True, False])
    monkeypatch.setattr('core.services.supervision.process_running', lambda _identity: next(running))
    controller.run()
    assert controller.policy.failed
    assert len(timestamps) == limit - 1
    if timestamps:
        assert timestamps[0] >= 1005.0


def test_second_handoff_after_adoption_does_not_trip_failure_latch(tmp_path, monkeypatch):
    controller, _, state = _controller(tmp_path, PolicyConfig(max_starts=1))
    controller.policy.record_start()
    controller._save_state()
    targets = iter([ProcessIdentity(pid=pid, created=float(pid), pgid=pid) for pid in (42, 43)])
    observed = []

    def monitor(identity):
        observed.append(identity.pid)
        if identity.pid == 43:
            controller._quit_requested = True

    monkeypatch.setattr(controller.coordinator, 'adopt_target', lambda **_kwargs: next(targets, None))
    monkeypatch.setattr(controller, '_monitor_adopted', monitor)
    controller.run()
    assert observed == [42, 43]
    assert not controller.policy.failed
    assert not state['spawns']


def test_retry_timer_can_expire_during_control_read(tmp_path, monkeypatch):
    controller, clock, _ = _controller(tmp_path, PolicyConfig())
    monkeypatch.setattr(controller, '_reload_external_control', lambda: clock.state.update(now=1006.0))
    sleeps = []
    controller._sleep = sleeps.append
    controller._wait(5.0)
    assert not sleeps


def test_controller_serial_retry_then_fail_lock(tmp_path):
    controller, _clock, state = _controller(tmp_path, PolicyConfig(retry_delay=5, window=60, max_starts=3))
    assert controller.run() == 0
    assert len(state['spawns']) == 3  # 三次启动后闭锁，不再重试
    assert controller.policy.failed is True


def test_controller_waits_five_seconds_between_retries(tmp_path):
    timestamps = []

    def on_spawn(_ctrl, _pid, now):
        timestamps.append(now)

    controller, _clock, _state = _controller(
        tmp_path, PolicyConfig(retry_delay=5, window=60, max_starts=3), on_spawn=on_spawn
    )
    controller.run()
    assert len(timestamps) == 3
    assert timestamps[1] - timestamps[0] >= 5.0
    assert timestamps[2] - timestamps[1] >= 5.0


def test_controller_stop_cancels_pending_retry(tmp_path):
    def on_spawn(ctrl, _pid, _now):
        ctrl.policy.request_stop()

    controller, _clock, state = _controller(
        tmp_path, PolicyConfig(retry_delay=5, window=60, max_starts=5), on_spawn=on_spawn
    )
    controller.run()
    assert len(state['spawns']) == 1  # 只启动一次，未重试
    assert controller.policy.stop_requested is True


def test_controller_exclusive_startup_uses_flock(tmp_path):
    first = SupervisionController(tmp_path, ['python', 'child.py'])
    second = SupervisionController(tmp_path, ['python', 'child.py'])
    fd = first._acquire_lock()
    assert fd is not None
    try:
        assert second._acquire_lock() is None  # 第二实例被拒
    finally:
        os.close(fd)


def test_controller_does_not_spawn_when_updater_claims_lock_after_hold_off(tmp_path, monkeypatch):
    controller, _, state = _controller(tmp_path, PolicyConfig(), budget=1.0)
    fd = update_supervisor.acquire_deploy_lock(tmp_path)
    assert fd is not None
    try:
        monkeypatch.setattr(controller.coordinator, 'hold_off', lambda: (False, ''))
        controller.run()
        assert state['spawns'] == []
    finally:
        os.close(fd)


# ==================== CLI 配置门控 ====================


def test_cli_disabled_by_default(tmp_path):
    (tmp_path / 'config').mkdir()
    (tmp_path / 'config' / 'settings.yaml').write_text('supervision:\n  enabled: false\n', encoding='utf-8')
    assert main(['run', str(tmp_path)]) == 0


def test_cli_reset_queues_request_for_supervisor(tmp_path):
    assert main(['reset', str(tmp_path)]) == 0
    controller = SupervisionController(tmp_path, ['python', 'child.py'])
    controller.policy.failed = True
    controller._save_state()
    assert json.loads(controller.control_path.read_text(encoding='utf-8')) == {'reset_requested': True}
    assert controller._read_state_file()['failed'] is True
    controller._reload_external_control()
    assert controller._read_state_file()['failed'] is False


@pytest.mark.asyncio
async def test_owner_stop_route_auth_and_managed_gate(tmp_path, monkeypatch):
    from core.application import Application
    from web import api, auth
    from web.tools._bot import restart

    app = Application()
    app._stop_event = asyncio.Event()
    assert app.request_restart()
    monkeypatch.setattr(restart, 'get_app', lambda: app)
    monkeypatch.setattr(restart, '_base_dir', str(tmp_path))
    monkeypatch.setenv(SUPERVISED_ENV, '1')
    route = next(r for r in api.get_routes() if r.method == 'POST' and r.path == '/api/bot/stop')
    req = make_mocked_request('POST', route.path)
    monkeypatch.setattr(auth, 'validate_token', lambda _: False)
    stop = tmp_path / 'data' / STOP_FILE
    assert (await route.handler(req)).status == 401
    assert not stop.exists()
    monkeypatch.setattr(auth, 'validate_token', lambda _: True)
    rejected = make_mocked_request('POST', route.path, headers={'Host': 'local.test', 'Origin': 'http://other.test'})
    assert (await route.handler(rejected)).status == 403
    assert not stop.exists()
    monkeypatch.delenv(SUPERVISED_ENV)
    assert (await route.handler(req)).status == 409
    assert not stop.exists()
    monkeypatch.setenv(SUPERVISED_ENV, '1')
    assert (await route.handler(req)).status == 200
    assert stop.is_file()
    assert not app.restart_requested
    assert json.loads((stop.parent / CONTROL_FILE).read_text(encoding='utf-8'))['start_requested'] is False


# ==================== 真实子进程验收 ====================


def _write_settings(tmp_path, retry_delay, window, max_starts):
    (tmp_path / 'config').mkdir(parents=True, exist_ok=True)
    (tmp_path / 'config' / 'settings.yaml').write_text(
        'supervision:\n'
        '  enabled: true\n'
        f'  retry_delay: {retry_delay}\n'
        f'  window: {window}\n'
        f'  max_starts: {max_starts}\n',
        encoding='utf-8',
    )


def _child_script(tmp_path):
    script = tmp_path / 'child.py'
    launches = tmp_path / 'launches.txt'
    script.write_text(
        'import os, sys\n'
        f'with open({str(launches)!r}, "a") as f:\n'
        '    f.write(str(os.getpid()) + "\\n")\n'
        'sys.exit(1)\n',
        encoding='utf-8',
    )
    return script, launches


def _wait_for(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


def _launch_count(launches):
    if not launches.is_file():
        return 0
    return len(launches.read_text(encoding='utf-8').strip().splitlines())


def _stop_process(proc):
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


@pytest.mark.slow
def test_supervised_process_recovers_then_fail_locks(tmp_path):
    _write_settings(tmp_path, retry_delay=5, window=60, max_starts=2)
    script, launches = _child_script(tmp_path)
    proc = subprocess.Popen(
        [sys.executable, '-m', 'core.services.supervision', str(tmp_path), '--', sys.executable, str(script)],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        state_file = tmp_path / 'data' / 'supervision.json'

        def failed():
            if not state_file.is_file():
                return False
            return json.loads(state_file.read_text(encoding='utf-8')).get('failed') is True

        assert _wait_for(failed, 20), '监督器未在限时内标记失败'
        pids = launches.read_text(encoding='utf-8').strip().splitlines()
        assert len(pids) == 2  # 仅 2 次启动（max_starts=2），含 5 秒重试等待
        assert len(set(pids)) == 2  # 每次启动是不同进程

        main(['reset', str(tmp_path)])
        main(['start', str(tmp_path)])
        assert _wait_for(lambda: _launch_count(launches) == 3, 10), '复位并启动后未观察到第三次拉起'
    finally:
        _stop_process(proc)


@pytest.mark.slow
def test_supervised_rate_limit_and_manual_reset(tmp_path):
    _write_settings(tmp_path, retry_delay=0.2, window=2, max_starts=3)
    script, launches = _child_script(tmp_path)
    proc = subprocess.Popen(
        [sys.executable, '-m', 'core.services.supervision', str(tmp_path), '--', sys.executable, str(script)],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        state_file = tmp_path / 'data' / 'supervision.json'

        def failed():
            if not state_file.is_file():
                return False
            return json.loads(state_file.read_text(encoding='utf-8')).get('failed') is True

        assert _wait_for(failed, 10), '监督器未在限时内标记失败'
        assert _launch_count(launches) == 3

        time.sleep(2.5)  # 窗口过去后仍保持停止
        assert _launch_count(launches) == 3

        main(['reset', str(tmp_path)])
        main(['start', str(tmp_path)])
        assert _wait_for(lambda: _launch_count(launches) == 4, 10), '复位并启动后未观察到再次拉起'
    finally:
        _stop_process(proc)
