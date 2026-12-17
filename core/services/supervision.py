"""进程崩溃自动恢复的监督切片 (Issue #207)。

可复用的策略与控制器：单实例独占启动、真实子进程身份跟踪、失败后 5 秒重试、
任意连续 60 秒内最多 5 次启动（含首次），超限后停止自动重试并标记失败，须手动复位；
明确停机取消待执行的自动重试；串行重启，任意时刻至多一个受管实例。

本模块刻意不导入应用：崩溃的目标版本不能拖垮监督器。它通过读取框架更新器已有的
事务状态（部署锁与 pending 状态）与更新器协调，而不是拉起竞争实例。更新交接确认
或回滚后，接管 ``target_process`` 记录的存活进程（回滚路径由
``web/tools/_updater/supervisor.run_target`` 记录），不另起竞争实例。
POSIX 专属（flock），与 ``web/tools/_updater/supervisor.py`` 一致。

应用级停机/交接契约（``Application.request_restart`` / ``request_stop`` /
``begin_update_handoff`` / ``complete_update_handoff`` / ``cancel_update_handoff``）
由应用提供。本切片通过 ``config/settings.yaml`` 的 ``supervision`` 段接线，默认关闭。

运行入口（受管服务主进程）：

    python -m core.services.supervision <base_dir> [-- <command...>]
    python -m core.services.supervision reset <base_dir>
    python -m core.services.supervision stop  <base_dir>
    python -m core.services.supervision start <base_dir>

停机/启动语义：``stop`` 子命令登记明确停机，监督器停止受管子进程后保持运行、
等待 ``start``；``start`` 子命令解除停机并启动。SIGTERM/SIGINT（服务停止或关机）
同样停止子进程但让监督器退出。服务开机或手动启动使用 ``service``，恢复运行使用
``run``。停机标记保存在 ``data/supervision.stop``，先于停止子进程写入。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import psutil

try:
    import fcntl
except ImportError:  # Windows: 监督器拒绝运行，与更新器一致
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger('ElainaBot.supervision')

STATE_FILE = 'supervision.json'
CONTROL_FILE = 'supervision.control'
STOP_FILE = 'supervision.stop'
LOCK_FILE = 'supervision.lock'
SUPERVISED_ENV = 'ELAINABOT_SUPERVISED'

# 与 web.tools._updater.supervisor.ACTIVE 保持一致；无法导入时用本地兜底。
_ACTIVE_STATUSES = ('switching', 'awaiting_restart', 'awaiting_ws', 'rolling_back')


def platform_supported() -> bool:
    """监督依赖 POSIX flock；与更新器在同一平台可用。"""
    return os.name == 'posix' and fcntl is not None


@contextlib.contextmanager
def _control_mutex(base: Path):
    path = base / 'data' / 'supervision-control.lock'
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _record_stop(base: Path) -> None:
    stop = base / 'data' / STOP_FILE
    with contextlib.suppress(FileExistsError):
        stop.touch(exist_ok=False)


def request_stop(base: Path) -> None:
    """Persist explicit stop before the supervisor signals its child."""
    with _control_mutex(base):
        _record_stop(base)
        _write_control(base, start_requested=False)


@dataclass(frozen=True)
class PolicyConfig:
    retry_delay: float = 5.0
    window: float = 60.0
    max_starts: int = 5


@dataclass(frozen=True)
class ProcessIdentity:
    """绑定进程身份，避免 PID 复用导致误判。"""

    pid: int
    created: float
    pgid: int

    def as_dict(self) -> dict:
        return {'pid': self.pid, 'created': self.created, 'pgid': self.pgid}

    @classmethod
    def from_dict(cls, data: dict) -> ProcessIdentity:
        return cls(pid=int(data['pid']), created=float(data['created']), pgid=int(data['pgid']))


def identity_of(process: psutil.Process) -> ProcessIdentity:
    """读取一个存活进程的身份。"""
    return ProcessIdentity(pid=process.pid, created=process.create_time(), pgid=os.getpgid(process.pid))


def matching_process(identity: ProcessIdentity) -> psutil.Process | None:
    """按 PID、创建时间和进程组匹配进程，跳过已回收的 PID。"""
    try:
        process = psutil.Process(identity.pid)
        if (
            process.create_time() == identity.created
            and process.status() != psutil.STATUS_ZOMBIE
            and os.getpgid(identity.pid) == identity.pgid
        ):
            return process
    except (ProcessLookupError, psutil.NoSuchProcess):
        return None
    return None


def process_running(identity: ProcessIdentity) -> bool:
    return matching_process(identity) is not None


class SupervisionPolicy:
    """纯策略：启动窗口、重试、闭锁与停机意图。时间由外部注入以便确定性测试。"""

    def __init__(self, config: PolicyConfig | None = None, clock=time.monotonic):
        self.config = config or PolicyConfig()
        self._clock = clock
        self._starts: deque[float] = deque()
        self.failed = False
        self.failed_reason = ''
        self.stop_requested = False

    def starts_in_window(self, now: float | None = None) -> int:
        now = now if now is not None else self._clock()
        cutoff = now - self.config.window
        while self._starts and self._starts[0] <= cutoff:
            self._starts.popleft()
        return len(self._starts)

    def can_start(self, now: float | None = None) -> tuple[bool, str]:
        if self.stop_requested:
            return False, '停机意图已登记，需明确启动'
        if self.failed:
            return False, '连续启动失败已闭锁，需手动复位'
        if self.starts_in_window(now) >= self.config.max_starts:
            return False, '启动次数已达滚动窗口上限'
        return True, ''

    def record_start(self, now: float | None = None) -> None:
        now = now if now is not None else self._clock()
        self.starts_in_window(now)
        self._starts.append(now)

    def on_failure(self, now: float | None = None) -> tuple[str, float | None]:
        """返回 (动作, 等待秒数)。动作取值 'retry' 或 'fail_lock'。"""
        now = now if now is not None else self._clock()
        if self.starts_in_window(now) >= self.config.max_starts:
            self.failed = True
            self.failed_reason = f'{self.config.window:.0f} 秒内启动 {self.config.max_starts} 次仍未成功'
            return 'fail_lock', None
        return 'retry', self.config.retry_delay

    def request_stop(self) -> None:
        self.stop_requested = True

    def clear_stop(self) -> None:
        self.stop_requested = False

    def reset(self) -> None:
        self.failed = False
        self.failed_reason = ''
        self._starts.clear()

    def load_timestamps(self, starts: list[float]) -> None:
        self._starts = deque(sorted(starts))


@dataclass
class SupervisionState:
    """落盘的监督状态：停机意图与闭锁跨进程存活。"""

    stop_requested: bool = False
    failed: bool = False
    failed_reason: str = ''
    starts: list[float] = field(default_factory=list)
    child: dict | None = None
    supervisor_pid: int | None = None
    boot_time: float | None = None

    def to_dict(self) -> dict:
        return {
            'stop_requested': self.stop_requested,
            'failed': self.failed,
            'failed_reason': self.failed_reason,
            'starts': list(self.starts),
            'child': self.child,
            'supervisor_pid': self.supervisor_pid,
            'boot_time': self.boot_time,
        }

    @classmethod
    def from_dict(cls, data: dict) -> SupervisionState:
        starts = data.get('starts')
        if not isinstance(starts, list) or any(not isinstance(s, (int, float)) for s in starts):
            starts = []
        child = data.get('child')
        return cls(
            stop_requested=bool(data.get('stop_requested')),
            failed=bool(data.get('failed')),
            failed_reason=str(data.get('failed_reason') or ''),
            starts=[float(s) for s in starts],
            child=child if isinstance(child, dict) else None,
            supervisor_pid=data.get('supervisor_pid') if isinstance(data.get('supervisor_pid'), int) else None,
            boot_time=data.get('boot_time') if isinstance(data.get('boot_time'), (int, float)) else None,
        )


class UpdaterCoordinator:
    """与框架更新器协调：交接期间不拉起竞争实例，交接确认/回滚后接管存活进程。

    只读取更新器已有的持久状态（``data/update_pending.json``）与部署锁做保守判断，
    不导入应用，也不启动候选版本。交接被中断时区分「无事务」与「事务不可读」：
    事务文件存在但读不出状态时让位并记录需人工检查，避免盲目重试造成双实例。
    """

    def __init__(self, base_dir: str | Path):
        self.base_dir = Path(base_dir)

    @property
    def pending_path(self) -> Path:
        return self.base_dir / 'data' / 'update_pending.json'

    def _updater(self):
        from web.tools._updater import supervisor

        return supervisor

    def _state(self) -> dict:
        try:
            state = self._updater().read_state(self.base_dir)
            return dict(state) if isinstance(state, dict) else {}
        except (ImportError, OSError, ValueError):
            return {}

    def transaction_state(self) -> tuple[bool, str | None]:
        """返回 (是否存在待处理事务, 当前状态)。状态为 None 表示无事务或事务不可读。"""
        if not self.pending_path.is_file():
            return False, None
        state = self._state()
        if not state:
            return True, None  # 事务文件存在但不可读，保守按「不可确认」处理
        status = state.get('status')
        return True, status if isinstance(status, str) else None

    def _lock_held(self) -> bool:
        try:
            supervisor = self._updater()
        except ImportError:
            return False
        if not supervisor.platform_supported():
            return False
        return bool(supervisor.deploy_lock_held(self.base_dir))

    def acquire_deploy_lock(self) -> int | None:
        return cast('int | None', self._updater().acquire_deploy_lock(self.base_dir))

    def hold_off(self) -> tuple[bool, str]:
        """部署锁涵盖回滚完成到原版本登记身份的时间。"""
        if self._lock_held():
            return True, '部署锁由更新进程持有'
        has_pending, status = self.transaction_state()
        if has_pending and status is None:
            return True, '更新事务状态不可读，需人工检查'
        if status in _ACTIVE_STATUSES:
            try:
                updater = self._updater()
                fd = self.acquire_deploy_lock()
                if fd is None:
                    return True, '部署锁由更新进程持有'
                try:
                    state = updater.take_over(self.base_dir)
                    if state and state.get('status') != 'rolled_back':
                        return True, '中断的更新未能回滚，需人工检查'
                finally:
                    os.close(fd)
            except (KeyError, OSError, ValueError):
                return True, '中断的更新无法恢复，需人工检查'
        if status == 'rollback_failed':
            return True, '更新回滚失败，需人工检查'
        if has_pending and status not in (*_ACTIVE_STATUSES, 'confirmed', 'rolled_back'):
            return True, '更新事务状态未知，需人工检查'
        return False, ''

    def adopt_target(self, *, stopping: bool = False) -> ProcessIdentity | None:
        """返回终态事务的存活进程身份；停机时也核对交接中的候选进程。

        确认路径由 ``run_target`` 记录候选身份；回滚路径由
        ``run_target`` 同样记录回滚后重启的原版本身份。
        """
        state = self._state()
        statuses: tuple[str, ...] = ('confirmed', 'rolled_back')
        if stopping:
            statuses += ('awaiting_ws', 'rolling_back')
        if state.get('status') not in statuses:
            return None
        target = state.get('target_process')
        if not isinstance(target, dict):
            return None
        with contextlib.suppress(KeyError, TypeError, ValueError):
            identity = ProcessIdentity.from_dict(target)
            if process_running(identity):
                return identity
        return None


class SupervisionController:
    """受管监督循环：独占启动、串行拉起、身份跟踪、限速重试与明确停机。"""

    def __init__(
        self,
        base_dir: str | Path,
        command: list[str],
        *,
        config: PolicyConfig | None = None,
        clock=time.monotonic,
        sleep=time.sleep,
        spawn=None,
        identity_of_child=None,
        poll=None,
        terminate=None,
        kill=None,
        coordinator: UpdaterCoordinator | None = None,
        poll_interval: float = 0.1,
    ):
        self.base_dir = Path(base_dir)
        self.command = list(command)
        self.policy = SupervisionPolicy(config, clock=clock)
        self._clock = clock
        self._sleep = sleep
        self._spawn = spawn or self._default_spawn
        self._identity_of_child = identity_of_child or self._default_identity
        self._poll = poll or (lambda child: child.poll())
        self._terminate = terminate or self._default_terminate
        self._kill = kill or self._default_kill
        self.coordinator = coordinator if coordinator is not None else UpdaterCoordinator(self.base_dir)
        self.poll_interval = poll_interval

        self._state = SupervisionState()
        self._boot_time = psutil.boot_time()
        self._lock_fd: int | None = None
        self._quit_requested = False
        self._external_start = False

    # ===== 路径与落盘 =====

    @property
    def state_path(self) -> Path:
        return self.base_dir / 'data' / STATE_FILE

    @property
    def control_path(self) -> Path:
        return self.base_dir / 'data' / CONTROL_FILE

    @property
    def lock_path(self) -> Path:
        return self.base_dir / 'data' / LOCK_FILE

    def _read_state_file(self) -> dict:
        try:
            data = json.loads(self.state_path.read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_state(self) -> None:
        self._state.stop_requested = self.policy.stop_requested
        self._state.failed = self.policy.failed
        self._state.failed_reason = self.policy.failed_reason
        self._state.starts = list(self.policy._starts)
        self._state.supervisor_pid = os.getpid()
        self._state.boot_time = self._boot_time
        self._write_state(self._state.to_dict())

    def _write_state(self, data: dict) -> None:
        path = self.state_path
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(temporary, path)

    def _load_state(self) -> None:
        self._state = SupervisionState.from_dict(self._read_state_file())
        self.policy.stop_requested = self._state.stop_requested
        self.policy.failed = self._state.failed
        self.policy.failed_reason = self._state.failed_reason
        # 单调时钟以本次开机为参考，旧启动时间不能用于本次限速。
        self.policy.load_timestamps(self._state.starts if self._state.boot_time == self._boot_time else [])

    def _read_control_file(self) -> dict:
        try:
            data = json.loads(self.control_path.read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _clear_control_file(self) -> None:
        with contextlib.suppress(OSError):
            self.control_path.unlink(missing_ok=True)

    def _reload_external_control(self) -> None:
        with _control_mutex(self.base_dir):
            self._apply_external_control()

    def _apply_external_control(self) -> None:
        data = self._read_control_file()
        changed = False
        if data.get('reset_requested'):
            self.policy.reset()
            changed = True
        if self._quit_requested or data.get('stop_requested'):
            _record_stop(self.base_dir)
        if (self.base_dir / 'data' / STOP_FILE).exists():
            changed |= not self.policy.stop_requested
            self.policy.request_stop()
            self._external_start = False
        elif data.get('start_requested'):
            self._external_start = True
            self.policy.clear_stop()
            changed = True
        if changed or self._state.stop_requested != self.policy.stop_requested:
            self._save_state()
        if data:
            self._clear_control_file()

    # ===== 锁 =====

    def _acquire_lock(self) -> int | None:
        if not platform_supported():
            return None
        path = self.lock_path
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        return fd

    # ===== 进程操作 =====

    def _default_spawn(self):
        env = os.environ.copy()
        env[SUPERVISED_ENV] = '1'
        return subprocess.Popen(self.command, cwd=str(self.base_dir), env=env, start_new_session=True)

    def _default_identity(self, child) -> ProcessIdentity:
        return identity_of(psutil.Process(child.pid))

    def _default_terminate(self, child) -> None:
        with contextlib.suppress(psutil.NoSuchProcess, OSError):
            child.terminate()

    def _default_kill(self, child) -> None:
        with contextlib.suppress(psutil.NoSuchProcess, OSError):
            child.kill()

    def _stop_child(self, child, identity: ProcessIdentity) -> None:
        if not process_running(identity):
            return
        self._terminate(child)
        deadline = self._clock() + 3
        while self._clock() < deadline:
            if self._poll(child) is not None:
                return
            self._sleep(0.05)
        self._kill(child)

    # ===== 循环 =====

    def run(self, *, service_start: bool = False) -> int:
        if not platform_supported():
            log.error('此平台不支持受管监督（需要 POSIX flock）')
            return 1
        fd = self._acquire_lock()
        if fd is None:
            log.error('已有监督进程持有锁，拒绝重复启动')
            return 1
        self._lock_fd = fd
        try:
            self._install_signal_handlers()
            with _control_mutex(self.base_dir):
                self._load_state()
                if service_start:
                    (self.base_dir / 'data' / STOP_FILE).unlink(missing_ok=True)
                    self.policy.clear_stop()
                self._apply_external_control()
                self._save_state()
            return self._supervise_loop()
        finally:
            self._save_state()
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None

    def _install_signal_handlers(self) -> None:
        def _handle(signum, _frame):
            log.info('收到 %s，登记明确停机并停止子进程', signal.Signals(signum).name)
            self.policy.request_stop()
            self._quit_requested = True

        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, _handle)

    def _supervise_loop(self) -> int:
        pending = True  # 受管启动 = 一次明确启动
        hold_reason = ''
        if self._state.child:
            with contextlib.suppress(KeyError, TypeError, ValueError):
                previous = ProcessIdentity.from_dict(self._state.child)
                if process_running(previous):
                    self._monitor_adopted(previous)
            self._state.child = None
            self._save_state()
        while True:
            self._reload_external_control()
            if self._external_start:
                self._external_start = False
                self.policy.clear_stop()
                pending = True

            if self.policy.stop_requested:
                target = self.coordinator.adopt_target(stopping=True)
                if target is not None:
                    self._stop_adopted(target)
                if self._quit_requested:
                    return 0
                pending = False
                self._sleep(self.poll_interval)
                continue

            if self._quit_requested:
                return 0

            if self.policy.failed:
                pending = False
                self._sleep(self.poll_interval)
                continue

            if not pending:
                self._sleep(self.poll_interval)
                continue

            hold, reason = self.coordinator.hold_off()
            if hold:
                if hold_reason != reason:
                    log.info('暂停启动: %s', reason)
                    hold_reason = reason
                self._sleep(self.poll_interval)
                continue
            hold_reason = ''

            # 部署锁释放后再读终态，确保回滚进程的身份已登记。
            if self._adopt_and_supervise():
                continue

            ok, reason = self.policy.can_start()
            if not ok:
                log.info('暂停启动: %s', reason)
                self._sleep(self.poll_interval)
                continue

            # The updater can claim the lock after hold_off() returns. Keep
            # the lock through Popen, and recheck state under that same lock.
            try:
                deploy_fd = self.coordinator.acquire_deploy_lock()
            except (ImportError, OSError) as exc:
                log.error('无法取得部署锁，暂停启动: %s', exc)
                self._sleep(self.poll_interval)
                continue
            if deploy_fd is None:
                self._sleep(self.poll_interval)
                continue
            try:
                try:
                    has_pending, status = self.coordinator.transaction_state()
                    if (has_pending and status not in ('confirmed', 'rolled_back')) or self.coordinator.adopt_target():
                        continue
                    with _control_mutex(self.base_dir):
                        self._apply_external_control()
                        if self.policy.stop_requested or self._quit_requested:
                            continue
                        self.policy.record_start()
                        self._save_state()
                        child = self._spawn()
                finally:
                    os.close(deploy_fd)
            except Exception as exc:
                log.error('启动失败: %s', exc)
                action, wait = self.policy.on_failure()
                self._save_state()
                if action == 'fail_lock':
                    log.error('连续启动失败，停止自动重试并标记失败: %s', self.policy.failed_reason)
                    pending = False
                    continue
                if wait is not None:
                    self._wait(wait)
                continue

            identity = self._identity_of_child(child)
            self._state.child = identity.as_dict()
            self._save_state()
            log.info('已启动受管子进程: pid=%s', identity.pid)
            self._monitor(child, identity)

            if self._quit_requested or self.policy.stop_requested:
                pending = False
                continue

            # 计划交接期间让更新器决定结果，避免把旧进程退出计为失败。
            while not (self.policy.stop_requested or self._quit_requested):
                hold, reason = self.coordinator.hold_off()
                if not hold:
                    break
                if hold_reason != reason:
                    log.info('暂停启动: %s', reason)
                    hold_reason = reason
                self._wait(self.poll_interval)
            if self.policy.stop_requested or self._quit_requested:
                pending = False
                continue
            if self._adopt_and_supervise():
                continue

            action, wait = self.policy.on_failure()
            self._state.child = None
            self._save_state()
            if action == 'fail_lock':
                log.error('连续启动失败，停止自动重试并标记失败: %s', self.policy.failed_reason)
                pending = False
                continue
            log.info('子进程已退出，%s 秒后重试', wait)
            if wait is not None:
                self._wait(wait)

    def _adopt_and_supervise(self) -> bool:
        """终态事务若有存活目标则接管并监护；否则返回 False。

        返回 True 表示已接管（无论之后目标退出与否），调用方不得再拉起竞争实例；
        目标退出后按普通崩溃进入限速重试，由下一轮循环自然拉起。
        """
        adopted = self.coordinator.adopt_target()
        if adopted is None:
            return False
        log.info('更新事务已结束，接管存活进程 pid=%s', adopted.pid)
        self._state.child = adopted.as_dict()
        self._save_state()
        self._monitor_adopted(adopted)
        if self._quit_requested or self.policy.stop_requested:
            return True
        action, wait = self.policy.on_failure()
        self._state.child = None
        self._save_state()
        if action == 'fail_lock':
            log.error('连续启动失败，停止自动重试并标记失败: %s', self.policy.failed_reason)
            return True
        if wait is not None:
            self._wait(wait)
        return True

    def _monitor(self, child, identity: ProcessIdentity) -> None:
        while True:
            self._reload_external_control()
            if self._quit_requested or self.policy.stop_requested:
                log.info('停止受管子进程 pid=%s', identity.pid)
                self._stop_child(child, identity)
                return
            if self._poll(child) is not None:
                return
            self._sleep(self.poll_interval)

    def _monitor_adopted(self, identity: ProcessIdentity) -> None:
        while process_running(identity):
            self._reload_external_control()
            if self._quit_requested or self.policy.stop_requested:
                log.info('停止受管子进程 pid=%s', identity.pid)
                self._stop_adopted(identity)
                return
            self._sleep(self.poll_interval)

    def _stop_adopted(self, identity: ProcessIdentity) -> None:
        if not process_running(identity):
            return
        self._signal_adopted(identity, signal.SIGTERM)
        deadline = self._clock() + 3
        while self._clock() < deadline:
            if not process_running(identity):
                return
            self._sleep(0.05)
        self._signal_adopted(identity, signal.SIGKILL)

    def _signal_adopted(self, identity: ProcessIdentity, sig: int) -> None:
        with contextlib.suppress(psutil.NoSuchProcess, OSError):
            if process_running(identity) and os.getpgid(identity.pid) == identity.pgid == identity.pid:
                os.killpg(identity.pgid, sig)

    def _wait(self, seconds: float) -> None:
        """可被停机意图中断的等待，用于取消待执行的重试。"""
        deadline = self._clock() + seconds
        while self._clock() < deadline:
            self._reload_external_control()
            if self._quit_requested or self.policy.stop_requested:
                return
            remaining = deadline - self._clock()
            self._sleep(min(self.poll_interval, remaining))


def _load_config(base_dir: Path) -> tuple[bool, PolicyConfig]:
    """读取 personal 配置的 supervision 段；缺失或未启用时默认关闭。"""
    try:
        import yaml
    except ImportError:
        return False, PolicyConfig()
    for name in ('settings.yaml', 'settings.example.yaml'):
        path = base_dir / 'config' / name
        if not path.is_file():
            continue
        with contextlib.suppress(OSError, ValueError):
            data = yaml.safe_load(path.read_text(encoding='utf-8')) or {}
            if not isinstance(data, dict):
                continue
            section = data.get('supervision')
            if not isinstance(section, dict):
                return False, PolicyConfig()
            enabled = bool(section.get('enabled', False))
            config = PolicyConfig(
                retry_delay=float(section.get('retry_delay', 5.0)),
                window=float(section.get('window', 60.0)),
                max_starts=int(section.get('max_starts', 5)),
            )
            return enabled, config
    return False, PolicyConfig()


def _parse_argv(argv: list[str]) -> tuple[str, str, list[str]]:
    action = 'run'
    base_dir = '.'
    command: list[str] = []
    if argv and argv[0] in ('run', 'service', 'reset', 'stop', 'start'):
        action = argv[0]
        argv = argv[1:]
    if argv and argv[0] == '--':
        argv = argv[1:]
        command = argv
    elif argv:
        base_dir = argv[0]
        argv = argv[1:]
        if argv and argv[0] == '--':
            command = argv[1:]
        elif argv:
            command = argv
    return action, base_dir, command


def _default_command(base_dir: Path) -> list[str]:
    return [sys.executable, str(base_dir / 'main.py')]


def _write_control(base_dir: Path, **flags) -> None:
    path = base_dir / 'data' / CONTROL_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.update(flags)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temporary, path)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    action, base_dir, command = _parse_argv(argv)
    base = Path(base_dir).resolve()
    if not platform_supported():
        log.error('此平台不支持受管监督（需要 POSIX flock）')
        return 1
    if action == 'reset':
        with _control_mutex(base):
            _write_control(base, reset_requested=True)
        print('已登记解除启动失败闭锁；请使用 start 启动。')
        return 0
    if action == 'stop':
        request_stop(base)
        print('已登记明确停机；监督器将停止受管子进程并保持等待，直到明确启动。')
        return 0
    if action == 'start':
        with _control_mutex(base):
            _write_control(base, stop_requested=False, start_requested=True)
            (base / 'data' / STOP_FILE).unlink(missing_ok=True)
        print('已登记明确启动。')
        return 0

    enabled, config = _load_config(base)
    if not enabled:
        print('受管监督未启用（config/settings.yaml 的 supervision.enabled 为 false）。')
        return 0
    controller = SupervisionController(base, command or _default_command(base), config=config)
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    return controller.run(service_start=action == 'service')


if __name__ == '__main__':
    raise SystemExit(main())
