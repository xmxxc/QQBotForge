"""Durable single-account password intents; no remote retries or result-login probing."""

import asyncio
import hashlib
import json
import os
import secrets
import sqlite3
import stat
import time
from collections.abc import Awaitable, Callable
from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import uuid4

from cryptography.fernet import Fernet

from core.base.logger import PLUGIN, get_logger

from .password_protocol import ChangeInput, ChangeResult, RemoteStatus, Stage, VerifyInput, VerifyResult, change_password, verify_password
from .storage import ExtensionStore

Record = dict[str, Any]
log = get_logger(PLUGIN, '忍者必须死3')  # type: ignore[no-untyped-call]  # project logger is untyped
# Seconds between attempts to persist a decided remote result (seven writes over about 20 seconds).
RESULT_WRITE_RETRIES = (0.2, 0.5, 1, 2, 5, 10)
# After that, a decided result stays in this process; background flushes back off, then
# only an explicit recover retries (no busy loop, no unbounded blocking of entry points).
HELD_RESULT_RETRIES = (30, 60, 120, 300, 600)
MAX_VERIFICATION_ATTEMPTS = 2
# Remote results proving the remote password was not changed by this intent.
UNCHANGED_REMOTE = {RemoteStatus.NOT_SUBMITTED, RemoteStatus.REJECTED}
PUBLIC_FIELDS = (
    'id',
    'account',
    'state',
    'remote',
    'local',
    'error',
    'notification',
    'created_at',
    'committed_at',
    'cancel_requested',
    'verification',
    'verification_attempts',
)


class TaskError(ValueError):
    """Only fixed, safe messages cross the application boundary."""


class IntentKeyUnavailableError(TaskError):
    """The local encryption key was unavailable before the task could start."""


class SupersededError(TaskError):
    """This executor no longer owns the intent: released, cancelled, retried or completed."""


class AccountChangedError(TaskError):
    """The account record differs from the selected version."""


class SamePasswordError(TaskError):
    """A specified new password equals this account's current password."""


class GuardRefusedError(TaskError):
    """A caller's own precondition failed: raised by a ``confirm(guard=...)`` guard, and by a batch
    whose runner no longer owns it (cancelled, interrupted or taken over)."""


class IntentCipher:
    """External owner-only Fernet key; never automatically generated or stored in DB."""

    def __init__(self, key_file: str | None = None):
        self._fernet: Fernet | None = None
        try:
            path = key_file or os.environ.get('NINJA3_INTENT_KEY_FILE')
            if not path:
                return
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    return
                value = os.read(fd, 129).strip()
                if len(value) != 44:
                    return
                self._fernet = Fernet(value)
            finally:
                os.close(fd)
        except (OSError, ValueError):
            self._fernet = None

    def __repr__(self) -> str:
        return 'IntentCipher()'

    @property
    def ready(self) -> bool:
        return self._fernet is not None

    def seal(self, value: Record) -> str:
        if self._fernet is None:
            raise IntentKeyUnavailableError('待用密码密钥不可用，改密未开始')
        return self._fernet.encrypt(json.dumps(value, ensure_ascii=False).encode()).decode()

    def open(self, value: str) -> Record:
        try:
            if self._fernet is None:
                raise ValueError
            result = json.loads(self._fernet.decrypt(value.encode()))
            if isinstance(result, dict):
                return result
        except Exception:
            pass
        raise TaskError('待用密码无法恢复，账号保持暂停') from None


def password_format_error(new: str) -> str | None:
    """Platform rules for a new password (same as the protocol check); None when acceptable."""
    if not isinstance(new, str) or not 6 <= len(new.encode('utf-16-le')) // 2 <= 16:
        return '指定密码须为6到16个字符'
    if any(c.isspace() or c == '\ufeff' for c in new):
        return '指定密码不能包含空白字符'
    return None


def account_digest(row: str) -> str:
    return hashlib.sha256(row.encode()).hexdigest()


def random_password(old: str) -> str:
    while True:
        digits = f'{secrets.randbelow(10000):04d}'
        candidate = secrets.choice((f'{digits}xmx', f'xmx{digits}', f'{digits}xc', f'xc{digits}'))
        if candidate != old:
            return candidate


class PasswordTasks:
    def __init__(
        self,
        store: ExtensionStore,
        *,
        cipher: IntentCipher | None = None,
        protocol: Callable[..., Awaitable[ChangeResult]] = change_password,
        verifier: Callable[..., Awaitable[VerifyResult]] = verify_password,
        notify: Callable[[str, Record], Awaitable[str]],
        on_change: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.store = store
        self.cipher = cipher or IntentCipher()
        self.protocol = protocol
        self.verifier = verifier
        self.notify = notify
        self.on_change = on_change
        self.clock = clock
        self._start_guards: dict[tuple[str, str], Callable[[sqlite3.Connection, bool], bool]] = {}
        self.workers: dict[tuple[str, str], asyncio.Task[None]] = {}
        # Decided outcomes whose durable write failed; keyed by task, bound to the executor token.
        self.held: dict[tuple[str, str], tuple[str, Record, bool]] = {}
        self.flushers: dict[tuple[str, str], asyncio.Task[None]] = {}
        # Held outcomes being written and settled; like workers, they block retry/release/recover.
        self.flushing: dict[tuple[str, str], str] = {}
        self.closed = False

    @staticmethod
    def public(task: Record) -> Record:
        result = {key: task.get(key, 'not_attempted' if key == 'verification' else 0 if key == 'verification_attempts' else '') for key in PUBLIC_FIELDS}
        if 'trigger' in task:
            result['trigger'] = task['trigger']
        if task.get('admin_group'):
            result.update(admin_group=task['admin_group'], actor=task['actor'])
        return result

    @staticmethod
    def _read(conn: sqlite3.Connection, bot: str, key: str) -> Record:
        row = conn.execute('SELECT payload FROM ninja3_password_tasks WHERE bot=? AND id=?', (bot, key)).fetchone()
        if not row:
            raise TaskError('改密任务不存在')
        return dict(json.loads(row[0]))

    @staticmethod
    def _save(conn: sqlite3.Connection, bot: str, task: Record) -> None:
        conn.execute(
            'INSERT INTO ninja3_password_tasks(bot,id,account,active,payload) VALUES(?,?,?,?,?) '
            'ON CONFLICT(bot,id) DO UPDATE SET active=excluded.active,payload=excluded.payload',
            (bot, task['id'], task['account'], int(task['active']), json.dumps(task, ensure_ascii=False)),
        )

    async def initialize(self) -> None:
        def setup(conn: sqlite3.Connection) -> list[tuple[str, str]]:
            conn.execute(
                'CREATE TABLE IF NOT EXISTS ninja3_password_tasks '
                '(bot TEXT NOT NULL,id TEXT NOT NULL,account TEXT NOT NULL,active INTEGER NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(bot,id))'
            )
            conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS ninja3_one_password_intent ON ninja3_password_tasks(bot,account) WHERE active=1')
            conn.execute('PRAGMA user_version=2')
            recovery = []
            for bot, raw in conn.execute('SELECT bot,payload FROM ninja3_password_tasks WHERE active=1').fetchall():
                task = json.loads(raw)
                task.setdefault('verification', 'not_attempted')
                task.setdefault('verification_attempts', 0)
                if task['remote'] in {RemoteStatus.REPORTED_SUCCESS, RemoteStatus.VERIFIED_SUCCESS}:
                    recovery.append((bot, task['id']))
                elif task['state'] == 'submitting':
                    task.update(state='paused', remote=RemoteStatus.UNKNOWN, error='interrupted')
                elif task['state'] == 'verifying':
                    task.update(state='paused', remote=RemoteStatus.UNKNOWN, error='interrupted', verification='inconclusive')
                elif task['state'] in {'prepared', 'preparing'}:
                    task.update(state='paused', error='interrupted')
                self._save(conn, bot, task)
            return recovery

        recovery = await self.store.atomic(setup)
        for bot, key in recovery:
            # Restart only completes a known remote success locally; never calls protocol.
            await self.recover(bot, key)
        # A process restart does not silently perform another login.  The owner can
        # use the authenticated ``核验`` entry after restart; this keeps verification
        # bounded and makes restart behavior explicit while preserving the intent.

    def _read_only(self) -> sqlite3.Connection:
        """Zero-busy-timeout read-only connection: a locked/unavailable database denies immediately."""
        uri = Path(self.store.path).resolve().as_uri() + '?mode=ro'
        return sqlite3.connect(uri, uri=True, timeout=0)

    def paused_accounts(self, bot: str) -> set[str] | None:
        """Synchronous final-send gate. None means unreadable: fail closed.

        Separate read-only, zero-busy-timeout connection sees committed cross-process
        claims; a locked/unavailable database denies immediately rather than waiting.
        """
        if self.closed:
            return None
        try:
            with closing(self._read_only()) as conn:
                return {row[0] for row in conn.execute('SELECT account FROM ninja3_password_tasks WHERE bot=? AND active=1', (bot,))}
        except (sqlite3.Error, OSError):
            return None

    def is_paused(self, bot: str, account: str) -> bool:
        paused = self.paused_accounts(bot)
        return paused is None or account in paused

    def active_task_id(self, bot: str, account: str) -> str | None:
        """Return only the active task ID for an account, if readable."""
        if self.closed:
            return None
        try:
            with closing(self._read_only()) as conn:
                row = conn.execute(
                    'SELECT id FROM ninja3_password_tasks WHERE bot=? AND account=? AND active=1',
                    (bot, account),
                ).fetchone()
                return row[0] if row else None
        except (sqlite3.Error, OSError, ValueError):
            return None

    def query_current(self, bot: str, accounts: list[Record]) -> bool:
        """Final gate checks pause and exact persisted account snapshot without await."""
        if self.closed:
            return False
        try:
            with closing(self._read_only()) as conn:
                conn.execute('BEGIN')
                paused = {row[0] for row in conn.execute('SELECT account FROM ninja3_password_tasks WHERE bot=? AND active=1', (bot,))}
                for account in accounts:
                    if account['id'] in paused:
                        return False
                    row = self.store._account_row(conn, bot, account['id'])
                    if not row or json.loads(row) != account:
                        return False
                return True
        except (sqlite3.Error, OSError, ValueError):
            return False

    def _view(self, bot: str, task: Record) -> Record:
        view = self.public(task)
        if self.result_pending_save(bot, task):
            view['error'] = 'result_not_persisted'
        elif task['state'] == 'paused' and task['active'] and task['remote'] in UNCHANGED_REMOTE:
            actor = task['actor']
            if actor == 'backend':
                view['retry_via'] = 'web'
            elif actor.startswith('qq:') and not task.get('account_scope'):
                view['retry_via'] = 'qq'
        return view

    def result_pending_save(self, bot: str, task: Record) -> bool:
        """Whether this executor has settled the remote step for the durable attempt."""
        runner = task.get('runner')
        if not runner or not task['active'] or task['local'] == 'committed':
            return False
        key = (bot, task['id'])
        held = self.held.get(key)
        return self.flushing.get(key) == runner or (held is not None and held[0] == runner)

    async def list(self, bot: str) -> list[Record]:
        def read(conn: sqlite3.Connection) -> list[Record]:
            return [json.loads(row[0]) for row in conn.execute('SELECT payload FROM ninja3_password_tasks WHERE bot=? ORDER BY rowid', (bot,))]

        return [self._view(bot, task) for task in await self.store.atomic(read)]

    async def get(self, bot: str, key: str) -> Record:
        return self._view(bot, await self.store.atomic(lambda conn: self._read(conn, bot, key)))

    def _verification_busy(self, bot: str, key: str) -> bool:
        job = (bot, key)
        return job in self.workers or job in self.held or job in self.flushing

    @staticmethod
    def _awaits_verification(task: Record) -> bool:
        return bool(task['active'] and task['state'] == 'paused' and task['remote'] == RemoteStatus.UNKNOWN)

    def verification_status(self, bot: str, task: Record) -> str:
        """Current owner guidance for a linked task with an unknown or verified result."""
        if task['remote'] == RemoteStatus.VERIFIED_SUCCESS:
            return 'verified' if task['local'] == 'committed' else 'verified_pending_save'
        if task['state'] == 'verifying':
            return 'in_progress'
        if self.closed or self._verification_busy(bot, task['id']) or not self._awaits_verification(task):
            return 'unavailable'
        if task.get('verification_attempts', 0) >= MAX_VERIFICATION_ATTEMPTS:
            return 'exhausted'
        try:
            self._verification_input(bot, task)
        except TaskError:
            return 'key_unavailable'
        return 'available'

    async def select(
        self, bot: str, account: str, actor: str, *, guard: Callable[[sqlite3.Connection], None] | None = None, admin_group: str | None = None
    ) -> Record:
        if not account or self.closed:
            raise TaskError('请明确选择一个账号')

        def select(conn: sqlite3.Connection) -> Record:
            if guard is not None:
                guard(conn)
            account_row = self.store._account_row(conn, bot, account)
            if not account_row:
                raise TaskError('账号不存在')
            digest = account_digest(account_row)
            name = json.loads(account_row)['name']
            row = conn.execute('SELECT payload FROM ninja3_password_tasks WHERE bot=? AND account=? AND active=1', (bot, account)).fetchone()
            if row:
                return {**self.public(json.loads(row[0])), 'account_name': name}
            # Repeated selection by the same actor of an unchanged account shows the same task.
            row = conn.execute(
                'SELECT payload FROM ninja3_password_tasks WHERE bot=? AND account=? AND active=0 '
                "AND json_extract(payload,'$.state')='selected' AND json_extract(payload,'$.actor')=? "
                "AND json_extract(payload,'$.account_digest')=? AND json_extract(payload,'$.admin_group') IS ? ORDER BY rowid DESC LIMIT 1",
                (bot, account, actor, digest, admin_group),
            ).fetchone()
            if row:
                return {**self.public(json.loads(row[0])), 'account_name': name}
            task = self._selection(account, actor, digest)
            if admin_group is not None:
                task['admin_group'] = admin_group
            self._save(conn, bot, task)
            return {**self.public(task), 'account_name': name}

        return dict(await self.store.atomic(select))

    def _selection(self, account: str, actor: str, digest: str) -> Record:
        return dict(
            id=uuid4().hex,
            account=account,
            actor=actor,
            account_digest=digest,
            active=False,
            state='selected',
            remote=RemoteStatus.NOT_SUBMITTED,
            local='not_committed',
            error='',
            notification='not_attempted',
            verification='not_attempted',
            verification_attempts=0,
            created_at=self.clock(),
            cancel_requested=False,
        )

    def _prepare(self, bot: str, task: Record, account: Record, new_password: str | None = None) -> None:
        if new_password is not None and new_password == account['password']:
            raise SamePasswordError('指定密码与该账号旧密码相同')
        intent = dict(
            bot=bot,
            id=task['id'],
            account=task['account'],
            login=account['login'],
            area='86',
            old_password=account['password'],
            new_password=random_password(account['password']) if new_password is None else new_password,
        )
        task.update(active=True, state='prepared', intent=self.cipher.seal(intent))

    async def confirm(
        self,
        bot: str,
        key: str,
        actor: str,
        *,
        new_password: str | None = None,
        expect_digest: str | None = None,
        guard: Callable[[sqlite3.Connection], None] | None = None,
        on_claim: Callable[[sqlite3.Connection, Record], None] | None = None,
        start_guard: Callable[[sqlite3.Connection, bool], bool] | None = None,
        admin_group: str | None = None,
        guard_account_scope: bool = False,
    ) -> Record:
        """Default: an independent random password. ``new_password`` is an owner-specified value
        (callers must only pass it from a trusted entry); ``expect_digest`` pins the account version;
        ``guard`` runs inside the claim transaction and may refuse it (a caller's own precondition)."""
        if self.closed:
            raise TaskError('改密执行器已停止')
        if new_password is not None and (problem := password_format_error(new_password)):
            raise TaskError(problem)

        def claim(conn: sqlite3.Connection) -> tuple[Record, bool]:
            task = self._read(conn, bot, key)
            if task['actor'] != actor or task.get('admin_group') != admin_group:
                raise TaskError('请由选择账号的主人确认')
            if admin_group and (guard is None or start_guard is None or new_password is not None):
                raise GuardRefusedError('本群改密缺少当前授权')
            if task['state'] != 'selected':
                return task, False
            if guard is not None:
                guard(conn)
            row = conn.execute('SELECT payload FROM ninja3_password_tasks WHERE bot=? AND account=? AND active=1', (bot, task['account'])).fetchone()
            if row:
                return json.loads(row[0]), False
            account_row = self.store._account_row(conn, bot, task['account'])
            if not account_row:
                raise TaskError('账号不存在')
            digest = account_digest(account_row)
            if digest != task['account_digest'] or (expect_digest is not None and digest != expect_digest):
                raise AccountChangedError('账号在选择后变化，请重新选择并确认')
            # Atomic claim + encrypted intent + durable pause. No network before commit.
            self._prepare(bot, task, json.loads(account_row), new_password)
            if start_guard is not None and admin_group is None:
                task['account_scope' if guard_account_scope else 'emergency_scope'] = True
            self._save(conn, bot, task)
            if on_claim is not None:
                on_claim(conn, task)
            return task, True

        # The claim thread may finish after caller cancellation; it never sends HTTP.
        task, claimed = await self.store.atomic(claim)
        if claimed:
            if start_guard is not None:
                self._start_guards[bot, task['id']] = start_guard
            self._start(bot, task['id'])
        return self.public(task)

    def committed_credentials_match(self, bot, task, account):
        """Check whether an already committed overlapping task still covers these credentials."""
        try:
            intent = self._intent(bot, task)
        except TaskError:
            return False
        return account['login'] == intent['login'] and account['password'] == intent['new_password']

    async def resume_interrupted_emergency(self, bot, key, *, guard, start_guard):
        """Resume the same stored intent if restart happened before submission."""

        def claim(conn):
            task = self._read(conn, bot, key)
            if (
                self.closed
                or not task.get('emergency_scope')
                or not task['active']
                or task['state'] != 'paused'
                or task['remote'] != RemoteStatus.NOT_SUBMITTED
                or task['error'] != 'interrupted'
            ):
                return False
            guard(conn)
            self._intent(bot, task)
            task.update(state='prepared', runner=None, error='')
            self._save(conn, bot, task)
            return True

        if await self.store.atomic(claim):
            self._start_guards[bot, key] = start_guard
            self._start(bot, key)

    async def start_automatic(self, bot: str, account: str, consume_due: Callable[[sqlite3.Connection, Record], str | None]) -> None:
        """Consume a due trigger and claim its password task in the same transaction."""

        def claim(conn: sqlite3.Connection) -> str | None:
            row = self.store._account_row(conn, bot, account)
            if self.closed or not row:
                return None
            record = json.loads(row)
            if not (trigger := consume_due(conn, record)):
                return None
            if conn.execute('SELECT 1 FROM ninja3_password_tasks WHERE bot=? AND account=? AND active=1', (bot, account)).fetchone():
                return None
            task = self._selection(account, 'backend', account_digest(row))
            self._prepare(bot, task, record)
            task['trigger'] = trigger
            self._save(conn, bot, task)
            return task['id']

        if key := await self.store.atomic(claim):
            self._start(bot, key)

    def _start(self, bot: str, key: str) -> None:
        """Schedule a worker; it must still win the durable prepared→preparing claim."""
        worker = asyncio.create_task(self._run(bot, key))
        self.workers[(bot, key)] = worker

        def finished(done: asyncio.Task[None]) -> None:
            if self.workers.get((bot, key)) is done:
                self.workers.pop((bot, key))
                self._start_guards.pop((bot, key), None)
            if not done.cancelled():
                done.exception()  # Retrieve without exposing exception/intent in default task logs.

        worker.add_done_callback(finished)

    def _start_verification(self, bot: str, key: str) -> None:
        """Schedule bounded verification of a durable unknown without submitting again."""
        worker = asyncio.create_task(self._verify_run(bot, key))
        self.workers[(bot, key)] = worker

        def finished(done: asyncio.Task[None]) -> None:
            if self.workers.get((bot, key)) is done:
                self.workers.pop((bot, key))
            if not done.cancelled():
                done.exception()

        worker.add_done_callback(finished)

    def _intent(self, bot: str, task: Record) -> Record:
        intent = self.cipher.open(task['intent'])
        if any(intent.get(k) != v for k, v in {'bot': bot, 'id': task['id'], 'account': task['account']}.items()):
            raise TaskError('待用密码关联不符，账号保持暂停')
        return intent

    async def _mutate(
        self,
        bot: str,
        key: str,
        runner: str | None = None,
        *,
        guarded_state: str | None = None,
        reject_cancel: bool = False,
        **changes: Any,
    ) -> Record:
        """With runner: compare-and-set on the durable executor token and active intent."""

        def update(conn: sqlite3.Connection) -> Record:
            task = self._read(conn, bot, key)
            if runner is not None and (task.get('runner') != runner or not task['active']):
                raise SupersededError('改密意图已被放弃、重试或完成')
            if guarded_state is not None and task.get('state') != guarded_state:
                raise SupersededError('改密意图状态变化，账号保持暂停')
            if reject_cancel and (task.get('cancel_requested') or self.closed):
                raise SupersededError('改密已取消，账号保持暂停')
            task.update(changes)
            self._save(conn, bot, task)
            return task

        return dict(await self.store.atomic(update))

    def _owned(self, task: Record, runner: str | None, state: str) -> None:
        if task.get('runner') != runner or not task['active'] or task['state'] != state:
            raise SupersededError('改密意图状态变化，账号保持暂停')
        if task['cancel_requested'] or self.closed:
            raise SupersededError('改密已取消，账号保持暂停')

    def _start_allowed(self, conn: sqlite3.Connection, bot: str, task: Record, *, submitting: bool = False) -> bool:
        guard = self._start_guards.get((bot, task['id']))
        if not (task.get('emergency_scope') or task.get('admin_group') or task.get('account_scope')):
            return True
        if guard is not None and guard(conn, submitting):
            return True
        reason = 'emergency_scope_changed'
        if task.get('admin_group'):
            reason = 'admin_scope_changed'
        elif task.get('account_scope'):
            reason = 'account_scope_changed'
        task.update(state='released', active=False, error=reason)
        self._save(conn, bot, task)
        return False

    async def _claim_run(self, bot: str, key: str, runner: str) -> Record:
        """Start linearization point: only a still-active, uncancelled, unclaimed prepared intent runs."""

        def claim(conn: sqlite3.Connection) -> Record | None:
            task = self._read(conn, bot, key)
            self._owned(task, None, 'prepared')
            if not self._start_allowed(conn, bot, task):
                return None
            task.update(state='preparing', runner=runner)
            self._save(conn, bot, task)
            return task

        task = await self.store.atomic(claim)
        if task is None:
            raise SupersededError('改密确认范围已变化')
        return dict(task)

    async def _before_submit(self, bot: str, key: str, runner: str) -> None:
        """Submit linearization point: release/retry/cancel/restart before this commit wins."""

        def mark(conn: sqlite3.Connection) -> bool:
            task = self._read(conn, bot, key)
            self._owned(task, runner, 'preparing')
            if not self._start_allowed(conn, bot, task, submitting=True):
                return False
            task.update(state='submitting', remote=RemoteStatus.UNKNOWN)
            self._save(conn, bot, task)
            return True

        if not await self.store.atomic(mark):
            raise SupersededError('改密确认范围已变化')

    async def _run(self, bot: str, key: str) -> None:
        runner = uuid4().hex
        result: ChangeResult | None = None
        failure = 'cancelled'
        try:
            task = await self._claim_run(bot, key, runner)
            intent = self._intent(bot, task)
            result = await self.protocol(
                ChangeInput(intent['login'], intent['area'], intent['old_password'], intent['new_password']),
                before_submit=lambda: self._before_submit(bot, key, runner),
            )
        except asyncio.CancelledError:
            pass
        except SupersededError:
            failure = 'superseded'
        except Exception:
            failure = 'preparation'
            # Preserve a durable UNKNOWN marker if an injected protocol fails unexpectedly.
        # Separate shielded finalizer: cancellation of caller/runner never discards a
        # decisive result or interrupts local commit. Hard kill relies on durable state.
        finalizer = asyncio.create_task(self._finish(bot, key, runner, result, failure))
        try:
            await asyncio.shield(finalizer)
        except asyncio.CancelledError:
            if self.closed and not finalizer.done():
                finalizer.cancel()
            await asyncio.gather(finalizer, return_exceptions=True)

    def _verification_input(self, bot: str, task: Record) -> VerifyInput:
        try:
            intent = self._intent(bot, task)
            return VerifyInput(intent['login'], intent['area'], intent['new_password'])
        except (TaskError, KeyError):
            raise TaskError('待用密码无法恢复，请恢复同一密钥及读取权限并重载忍3插件，账号保持暂停') from None

    def _mark_verifying(self, conn: sqlite3.Connection, bot: str, task: Record, runner: str) -> VerifyInput:
        # Open the matching intent before charging an attempt. Persist the claim before any remote call.
        values = self._verification_input(bot, task)
        task.update(
            state='verifying',
            runner=runner,
            verification='running',
            verification_attempts=task.get('verification_attempts', 0) + 1,
        )
        self._save(conn, bot, task)
        return values

    async def _claim_verification(self, bot: str, key: str, runner: str) -> VerifyInput:
        def claim(conn: sqlite3.Connection) -> VerifyInput:
            task = self._read(conn, bot, key)
            if self.closed or not self._awaits_verification(task) or task.get('verification_attempts', 0) >= MAX_VERIFICATION_ATTEMPTS:
                raise SupersededError('未知结果核验条件已变化')
            return self._mark_verifying(conn, bot, task, runner)

        return await self.store.atomic(claim)

    async def _call_verifier(self, values: VerifyInput) -> VerifyResult:
        """Run a verifier in a detachable task so unload cannot await a hostile transport."""
        verifier: asyncio.Future[VerifyResult] = asyncio.ensure_future(self.verifier(values))
        try:
            return await asyncio.shield(verifier)
        except asyncio.CancelledError:
            verifier.cancel()

            def consume(done: asyncio.Future[VerifyResult]) -> None:
                if not done.cancelled():
                    done.exception()

            verifier.add_done_callback(consume)
            raise

    async def _verify_unknown(self, bot: str, key: str, runner: str, values: VerifyInput) -> None:
        """Verify the same sealed intent; a failed check never proves the password unchanged."""
        try:
            result = await self._call_verifier(values)
            if result.verified:
                changes = dict(
                    state='paused',
                    remote=RemoteStatus.VERIFIED_SUCCESS,
                    local='pending',
                    error='',
                    verification='verified',
                )
            else:
                changes = dict(
                    state='paused',
                    remote=RemoteStatus.UNKNOWN,
                    error='verification_' + result.error_code.value,
                    verification='inconclusive',
                )
        except SupersededError:
            return
        except Exception:
            changes = dict(state='paused', remote=RemoteStatus.UNKNOWN, error='verification_error', verification='inconclusive')
        try:
            await self._persist_outcome(bot, key, runner, changes, guarded=True)
        except SupersededError:
            return
        except (sqlite3.Error, OSError):
            self._hold(bot, key, runner, changes, guarded=True)
            return
        await self._settle(bot, key, runner)

    async def _verify_run(self, bot: str, key: str) -> None:
        runner = uuid4().hex
        try:
            values = await self._claim_verification(bot, key, runner)
            await self._verify_unknown(bot, key, runner, values)
        except asyncio.CancelledError:
            return
        except SupersededError:
            return
        except Exception:
            return

    async def _persist_outcome(self, bot: str, key: str, runner: str, changes: Record, *, guarded: bool = False) -> None:
        """A transient write failure must not turn a decisive remote result into unknown."""
        for delay in RESULT_WRITE_RETRIES:
            try:
                await self._mutate(bot, key, runner=runner, guarded_state='verifying' if guarded else None, reject_cancel=guarded, **changes)
                return
            except (sqlite3.Error, OSError):
                await asyncio.sleep(delay)
        await self._mutate(bot, key, runner=runner, guarded_state='verifying' if guarded else None, reject_cancel=guarded, **changes)

    async def _finish(self, bot: str, key: str, runner: str, result: ChangeResult | None, failure: str) -> None:
        verification_guard = False
        if result is not None and result.remote_status == RemoteStatus.UNKNOWN:
            try:
                # The submit marker is already durable.  Move this same executor into
                # verification before logging a result, so a release/retry/restart can
                # supersede it without a late login or write.
                def claim_automatic_verification(conn: sqlite3.Connection) -> VerifyInput | None:
                    current = self._read(conn, bot, key)
                    if current.get('runner') != runner or not current['active'] or current['state'] != 'submitting':
                        raise SupersededError('未知结果核验条件已变化')
                    if current['cancel_requested'] or self.closed:
                        current.update(state='paused', verification='skipped')
                        self._save(conn, bot, current)
                        return None
                    if current.get('verification_attempts', 0) >= MAX_VERIFICATION_ATTEMPTS:
                        raise SupersededError('未知结果核验次数已达上限')
                    return self._mark_verifying(conn, bot, current, runner)

                values = await self.store.atomic(claim_automatic_verification)
                try:
                    if values is not None:
                        verification_guard = True
                        verified = await self._call_verifier(values)
                        if verified.verified:
                            result = ChangeResult(Stage.VERIFY, RemoteStatus.VERIFIED_SUCCESS, verified.error_code)
                            failure = ''
                        else:
                            result = ChangeResult(Stage.VERIFY, RemoteStatus.UNKNOWN, verified.error_code)
                except SupersededError:
                    return
                except Exception:
                    result = ChangeResult(result.stage, RemoteStatus.UNKNOWN, result.error_code)
            except SupersededError:
                return
            except (TaskError, sqlite3.Error, OSError):
                # Keep the original unknown result when the local verification claim fails.
                pass
        if result is not None:
            changes = dict(
                state='paused',
                remote=result.remote_status,
                error=result.error_code.value,
                local='pending' if result.remote_status == RemoteStatus.REPORTED_SUCCESS else 'not_committed',
            )
            if result.remote_status == RemoteStatus.VERIFIED_SUCCESS:
                changes.update(local='pending', verification='verified')
            elif result.remote_status == RemoteStatus.UNKNOWN:
                changes.update(verification='inconclusive')
        else:
            # Unknown if the durable pre-submit marker was already crossed.
            changes = dict(state='paused', error=failure)
        try:
            await self._persist_outcome(bot, key, runner, changes, guarded=verification_guard)
        except SupersededError:
            # Result-write linearization point: a stale executor never touches a
            # released/retried/completed intent, its pause or the account.
            return
        except (sqlite3.Error, OSError):
            # Keep the decided outcome in this process instead of dropping it.
            self._hold(bot, key, runner, changes, guarded=verification_guard)
            return
        except Exception:
            # No raw exceptions or intent; active=1 and the durable marker keep it paused.
            return
        await self._settle(bot, key, runner)

    async def _settle(self, bot: str, key: str, runner: str | None) -> None:
        """Local commit and receipt for the attempt that wrote the result; a retried task is a new attempt."""
        try:
            task = await self.store.atomic(lambda conn: self._read(conn, bot, key))
            if task.get('runner') != runner:
                return
            if task['remote'] in {RemoteStatus.REPORTED_SUCCESS, RemoteStatus.VERIFIED_SUCCESS}:
                try:
                    await self._commit_local(bot, key)
                    if self.on_change is not None:
                        self.on_change(bot)
                except Exception:
                    await self._mutate(bot, key, runner=runner, error='local_commit_failed')
            await self._receipt(bot, key, runner)
        except Exception:
            # No raw exceptions or intent; active=1 keeps the account paused for recovery.
            return

    def _hold(self, bot: str, key: str, runner: str, changes: Record, *, guarded: bool = False) -> None:
        log.error('改密任务结果暂未落盘，已在进程内保留并稍后重试: %s', key)
        self.held[(bot, key)] = (runner, changes, guarded)
        if (bot, key) not in self.flushers and not self.closed:
            flusher = asyncio.create_task(self._flush_later(bot, key))
            self.flushers[(bot, key)] = flusher
            flusher.add_done_callback(lambda _: self.flushers.pop((bot, key), None))

    async def _flush_later(self, bot: str, key: str) -> None:
        for delay in HELD_RESULT_RETRIES:
            await asyncio.sleep(delay)
            try:
                if not await self._flush(bot, key):
                    return
            except (sqlite3.Error, OSError):
                continue
        # Still held: an explicit recover keeps trying while this process lives.

    async def _flush(self, bot: str, key: str) -> bool:
        """Write a held outcome under the same executor token; True if one was written."""
        # Taken before awaiting: a concurrent recover and background flush write and notify once.
        held = self.held.pop((bot, key), None)
        if held is None:
            return False
        runner, changes, guarded = held
        self.flushing[(bot, key)] = runner
        try:
            try:
                await self._mutate(bot, key, runner=runner, guarded_state='verifying' if guarded else None, reject_cancel=guarded, **changes)
            except SupersededError:
                log.error('改密任务保留结果已被新的任务状态取代，未写入: %s', key)
                return False
            except BaseException:
                # Not written (storage error or cancellation): hold it again unless re-held meanwhile.
                self.held.setdefault((bot, key), held)
                raise
            await self._settle(bot, key, runner)
            return True
        finally:
            self.flushing.pop((bot, key), None)

    async def _commit_local(self, bot: str, key: str) -> None:
        def commit(conn: sqlite3.Connection) -> None:
            task = self._read(conn, bot, key)
            if task['remote'] not in {RemoteStatus.REPORTED_SUCCESS, RemoteStatus.VERIFIED_SUCCESS} or task['local'] == 'committed' or not task['active']:
                return
            intent = self._intent(bot, task)
            row = self.store._account_row(conn, bot, task['account'])
            if not row:
                raise TaskError('账号记录缺失，等待本地恢复')
            account = json.loads(row)
            if account['login'] != intent['login'] or account['password'] not in (intent['old_password'], intent['new_password']):
                raise TaskError('账号凭据变化，等待本地恢复')
            # Keep enablement/scope and future emergency/pause flags untouched.
            account['password'] = intent['new_password']
            account['password_version'] = uuid4().hex
            self.store._clear_rotation_window(conn, bot, task['account'])
            conn.execute(
                'UPDATE extension_records SET payload=? WHERE bot=? AND collection=? AND id=?',
                (json.dumps(account, ensure_ascii=False), bot, 'accounts', task['account']),
            )
            task.update(state='completed', local='committed', active=False, error='', committed_at=self.clock())
            self._save(conn, bot, task)

        await self.store.atomic(commit)

    async def recover(self, bot: str, key: str) -> Record:
        if (bot, key) in self.flushing:
            raise TaskError('已确定结果正在写入，请稍后再恢复')
        try:
            if await self._flush(bot, key):
                return await self.get(bot, key)
        except (sqlite3.Error, OSError):
            raise TaskError('存储暂不可写，已确定结果仍保留在本进程，请稍后再恢复') from None
        task = await self.store.atomic(lambda conn: self._read(conn, bot, key))
        if task['remote'] not in {RemoteStatus.REPORTED_SUCCESS, RemoteStatus.VERIFIED_SUCCESS}:
            raise TaskError('仅允许恢复已确认成功的本地提交；未知结果保持暂停')
        try:
            await self._commit_local(bot, key)
            if self.on_change is not None:
                self.on_change(bot)
        except Exception:
            # The known remote success is already durable, even with a lost key/disk.
            return await self.get(bot, key)
        await self._receipt(bot, key, task.get('runner'))
        return await self.get(bot, key)

    async def verify(self, bot: str, key: str) -> Record:
        """Run one explicit owner-requested verification attempt for an unknown result."""
        if self.closed:
            raise TaskError('改密执行器已停止')
        if self._verification_busy(bot, key):
            raise TaskError('任务正在处理中，请稍后再核验')
        task = await self.store.atomic(lambda conn: self._read(conn, bot, key))
        if self.closed:
            raise TaskError('改密执行器已停止')
        if self._verification_busy(bot, key):
            raise TaskError('任务正在处理中，请稍后再核验')
        if not self._awaits_verification(task):
            raise TaskError('仅未知结果任务可以核验')
        if task.get('verification_attempts', 0) >= MAX_VERIFICATION_ATTEMPTS:
            raise TaskError('未知结果核验次数已达上限，请在后台人工核对')
        self._verification_input(bot, task)
        self._start_verification(bot, key)
        return await self.get(bot, key)

    async def retry(self, bot: str, key: str, actor: str) -> Record:
        """Resubmit the same sealed intent; only when the remote password provably did not change."""
        if self.closed:
            raise TaskError('改密执行器已停止')

        def claim(conn: sqlite3.Connection) -> Record:
            task = self._settled(conn, bot, key)
            if task['actor'] != actor or task.get('emergency_scope') or task.get('admin_group') or task.get('account_scope'):
                raise TaskError('请由选择账号的主人重试')
            # A new attempt: the previous not_submitted/rejected result described an unchanged remote.
            # Clearing the executor token supersedes any late worker of the previous attempt.
            task.update(state='prepared', runner=None, remote=RemoteStatus.NOT_SUBMITTED, error='', cancel_requested=False, notification='not_attempted')
            self._save(conn, bot, task)
            return task

        task = await self.store.atomic(claim)
        self._start(bot, key)
        return self.public(task)

    async def release(self, bot: str, key: str) -> Record:
        """Owner gives up an intent that never changed the remote password; old credentials stay valid."""

        def drop(conn: sqlite3.Connection) -> Record:
            task = self._settled(conn, bot, key)
            task.update(state='released', active=False)
            self._save(conn, bot, task)
            return task

        return self.public(await self.store.atomic(drop))

    def _settled(self, conn: sqlite3.Connection, bot: str, key: str) -> Record:
        task = self._read(conn, bot, key)
        busy = (bot, key) in self.workers or (bot, key) in self.held or (bot, key) in self.flushing
        if busy or task['state'] != 'paused' or not task['active']:
            raise TaskError('任务尚未结束或已解决')
        if task['remote'] not in UNCHANGED_REMOTE:
            raise TaskError('仅尚未提交或远端明确拒绝的任务可以重试或放弃；未知结果保持暂停')
        return task

    async def cancel(self, bot: str, key: str, *, selection_guard: Callable[[Record], None] | None = None) -> Record:
        def mark(conn: sqlite3.Connection) -> tuple[Record, bool]:
            task = self._read(conn, bot, key)
            if selection_guard is not None:
                selection_guard(task)
            if task['cancel_requested'] or task['state'] == 'completed':
                return task, False
            task['cancel_requested'] = True
            if task['state'] == 'selected':
                task['state'] = 'cancelled'
            elif task['state'] == 'prepared':
                task.update(state='paused', error='cancelled')
            elif task['state'] == 'verifying':
                task.update(state='paused', remote=RemoteStatus.UNKNOWN, error='cancelled', verification='inconclusive')
            self._save(conn, bot, task)
            return task, True

        task, first = await self.store.atomic(mark)
        worker = self.workers.get((bot, key))
        if first and worker is not None:
            worker.cancel()
        return self.public(task)

    async def _receipt(self, bot: str, key: str, runner: str | None) -> None:
        """Notify about one attempt (identified by its runner) and record the outcome only on that attempt."""
        task = await self.store.atomic(lambda conn: self._read(conn, bot, key))
        if task.get('runner') != runner or task['notification'] == 'sent':
            return
        try:
            status = await asyncio.wait_for(self.notify(bot, self._view(bot, task)), timeout=10)
            if status not in {'sent', 'failed', 'unknown', 'unavailable'}:
                status = 'unknown'
        except asyncio.CancelledError:
            # The request may already have reached the platform: record unknown, never "not sent".
            await asyncio.shield(self._record_notice(bot, key, runner, 'unknown'))
            raise
        except Exception:
            status = 'unknown'
        await self._record_notice(bot, key, runner, status)

    async def _record_notice(self, bot: str, key: str, runner: str | None, status: str) -> None:
        def record(conn: sqlite3.Connection) -> bool:
            task = self._read(conn, bot, key)
            if task.get('runner') != runner:
                return False
            if task['notification'] == 'sent':
                return True  # a concurrent receipt for this attempt already delivered; never downgrade
            task['notification'] = status
            self._save(conn, bot, task)
            return True

        # Completed tasks are no longer active, so this compares the attempt only.
        if not await self.store.atomic(record):
            log.warning('改密任务旧尝试回执已%s，任务已重试，未记入当前尝试: %s', status, key)

    async def shutdown(self) -> None:
        self.closed = True
        for flusher in list(self.flushers.values()):
            flusher.cancel()
        workers = list(self.workers.values())
        for worker in workers:
            if worker.cancelling() == 0:
                worker.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        if self.held:
            # Process exit loses only results the store never accepted; restart treats them as unknown.
            log.error('改密执行器停止时仍有 %d 个结果未落盘，重启后按未知暂停', len(self.held))
