"""Persistent Ninja3 emergency mode orchestration.

The mode is deliberately separate from password-task ownership.  Entering it
first commits a fail-closed row, then delegates each account to the normal
single-account task service.  A restart preserves the row and task IDs but
does not silently start another password change.
"""

import asyncio
import contextlib
import json
import os
import sqlite3
import time
from collections.abc import Awaitable, Callable
from contextlib import closing
from functools import partial
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from .password_tasks import AccountChangedError, IntentKeyUnavailableError, PasswordTasks, TaskError
from .storage import ExtensionStore

Record = dict[str, Any]
PUBLIC_FIELDS = ('state', 'phase', 'generation', 'accounts', 'created_at', 'updated_at', 'notification', 'error', 'exit_requested')
PUBLIC_ACCOUNT_FIELDS = ('account', 'name', 'status', 'task', 'reason')
INTENT_KEY_UNAVAILABLE = 'intent_key_unavailable'
ACCOUNT_CHANGED = 'account_changed'
ACCOUNT_REMOVED = 'account_removed'
_LIVE_RUNNERS: set[tuple[int, str]] = set()


class EmergencyError(ValueError):
    """Safe, owner-facing emergency mode errors."""


class _AccountRemovedError(AccountChangedError):
    """The queued account was removed before its password change was submitted."""


class EmergencyMode:
    def __init__(
        self,
        store: ExtensionStore,
        tasks: PasswordTasks,
        *,
        notify: Callable[[str, Record], Awaitable[str]],
        clock: Callable[[], float] = time.time,
    ):
        self.store = store
        self.tasks = tasks
        self.notify = notify
        self.clock = clock
        self.runners: dict[str, asyncio.Task[None]] = {}
        self._handoffs: set[asyncio.Task[Record]] = set()
        self.closed = False
        self._fail_closed: set[str] = set()
        self._locks: dict[str, asyncio.Lock] = {}
        self._active_cache: dict[str, bool] = {}
        self._ready = False
        self.runner_id = uuid4().hex

    @staticmethod
    def _read(conn: sqlite3.Connection, bot: str) -> Record | None:
        row = conn.execute('SELECT payload FROM ninja3_emergency WHERE bot=? AND id=?', (bot, 'state')).fetchone()
        return dict(json.loads(row[0])) if row else None

    @staticmethod
    def _save(conn: sqlite3.Connection, bot: str, state: Record) -> None:
        conn.execute(
            'INSERT INTO ninja3_emergency(bot,id,payload) VALUES(?,?,?) ON CONFLICT(bot,id) DO UPDATE SET payload=excluded.payload',
            (bot, 'state', json.dumps(state, ensure_ascii=False)),
        )

    @staticmethod
    def public(state: Record | None) -> Record:
        if state is None:
            return {
                'state': 'inactive',
                'phase': 'idle',
                'generation': None,
                'accounts': [],
                'created_at': None,
                'updated_at': None,
                'notification': 'not_attempted',
                'error': '',
                'exit_requested': False,
            }
        view = {key: state.get(key, [] if key == 'accounts' else '') for key in PUBLIC_FIELDS}
        view['accounts'] = [{key: item[key] for key in PUBLIC_ACCOUNT_FIELDS if key in item} for item in view['accounts']]
        return view

    def _read_only(self) -> sqlite3.Connection:
        uri = Path(self.store.path).resolve().as_uri() + '?mode=ro'
        return sqlite3.connect(uri, uri=True, timeout=0)

    def current(self, bot: str) -> bool:
        """Synchronous final-send gate: normal mode is allowed only when readable."""
        if self.closed or bot in self._fail_closed:
            return False
        try:
            with closing(self._read_only()) as conn:
                row = self._read(conn, bot)
        except (sqlite3.Error, OSError):
            return False
        active = bool(row and row.get('state') in {'active', 'starting'})
        self._active_cache[bot] = active
        return not active

    def active(self, bot: str) -> bool:
        if self.closed or bot in self._fail_closed:
            return True
        try:
            with closing(self._read_only()) as conn:
                row = self._read(conn, bot)
        except (sqlite3.Error, OSError):
            return True
        active = bool(row and row.get('state') in {'active', 'starting'})
        self._active_cache[bot] = active
        return active

    async def initialize(self) -> None:
        def setup(conn: sqlite3.Connection) -> None:
            conn.execute('CREATE TABLE IF NOT EXISTS ninja3_emergency (bot TEXT NOT NULL,id TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(bot,id))')
            for bot, raw in conn.execute('SELECT bot,payload FROM ninja3_emergency').fetchall():
                state = json.loads(raw)
                if state.get('state') in {'active', 'starting'} and state.get('phase') in {'starting', 'running'} and not self._runner_live(state):
                    # The prior process may have been killed while a child task was
                    # running.  Keep the fail-closed mode and its durable task IDs,
                    # but require an explicit owner command to resume pending items.
                    self._mark_interrupted(conn, bot, state, 'interrupted')

        await self.store.atomic(setup)
        rows = await self.store.atomic(lambda conn: conn.execute('SELECT bot,payload FROM ninja3_emergency').fetchall())
        self._active_cache = {bot: bool(json.loads(raw).get('state') in {'active', 'starting'}) for bot, raw in rows}
        self._ready = True

    def _lock(self, bot: str) -> asyncio.Lock:
        return self._locks.setdefault(bot, asyncio.Lock())

    async def _get(self, bot: str) -> Record | None:
        return cast(Record | None, await self.store.atomic(lambda conn: self._read(conn, bot)))

    def _start(self, bot: str, generation: str) -> bool:
        previous = self.runners.get(bot)
        if self.closed or (previous is not None and not previous.done()):
            return False
        runner = asyncio.create_task(self._run(bot, generation))
        self.runners[bot] = runner

        def finished(done: asyncio.Task[None]) -> None:
            if self.runners.get(bot) is done:
                self.runners.pop(bot, None)
            if not done.cancelled():
                done.exception()

        runner.add_done_callback(finished)
        return True

    @staticmethod
    def _runner_live(state: Record) -> bool:
        runner = state.get('runner')
        pid = state.get('runner_pid')
        if not runner or not isinstance(pid, int):
            return False
        if (pid, runner) in _LIVE_RUNNERS:
            return True
        if pid == os.getpid():
            return False
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError, OSError):
            return False
        return True

    def _mark_interrupted(self, conn: sqlite3.Connection, bot: str, state: Record, error: str) -> None:
        state.update(runner=None, runner_pid=None, phase='interrupted', error=error, updated_at=self.clock())
        for item in state['accounts']:
            if item.get('status') == 'running' and not item.get('task'):
                item['status'] = 'pending'
        self._save(conn, bot, state)

    async def _interrupt(self, bot: str, generation: str | None = None, error: str = 'interrupted') -> Record | None:
        def interrupt(conn: sqlite3.Connection) -> Record | None:
            state = self._read(conn, bot)
            if (
                state and state.get('runner') == self.runner_id and state['phase'] in {'starting', 'running'}
                and (generation is None or state['generation'] == generation)
            ):
                self._mark_interrupted(conn, bot, state, error)
            return state

        return cast(Record | None, await self.store.atomic(interrupt))

    async def _claim_runner(self, bot: str, generation: str) -> Record:
        def claim(conn: sqlite3.Connection) -> Record:
            state = self._read(conn, bot)
            if self.closed:
                raise EmergencyError('紧急改密执行器已停止')
            if not state or state['generation'] != generation or state['state'] != 'active' or state['phase'] != 'starting':
                raise EmergencyError('紧急模式已变化，请查看后台状态')
            if state.get('runner') != self.runner_id:
                raise EmergencyError('紧急模式由另一进程执行，请稍后查看状态')
            state.update(phase='running', updated_at=self.clock())
            self._save(conn, bot, state)
            return state

        return dict(await self.store.atomic(claim))

    @staticmethod
    def transition_state(state):
        return state['generation'], state['state'], state['phase']

    def _check_transition(self, state, expected, allowed):
        if allowed is not None and not allowed():
            raise EmergencyError('主人或菜单已变化，请重新打开主人菜单')
        if expected is not None and self.transition_state(self.public(state)) != expected:
            raise EmergencyError('紧急模式已变化，请重新打开主人菜单')

    @staticmethod
    def _account_rows(conn, bot):
        return conn.execute(
            "SELECT id, json_extract(payload,'$.name'), json_extract(payload,'$.identity_version') "
            "FROM extension_records WHERE bot=? AND collection='accounts' ORDER BY rowid",
            (bot,),
        ).fetchall()

    @staticmethod
    def _entry_accounts(rows, existing):
        if existing and existing.get('state') in {'active', 'starting'}:
            pending = {item['account'] for item in existing['accounts'] if item['status'] in {'pending', 'running'}}
            rows = [row for row in rows if row[0] in pending]
        return frozenset((account, identity_version) for account, _, identity_version in rows)

    async def review_entry(self, bot):
        def snapshot(conn):
            existing = self._read(conn, bot)
            return self.transition_state(self.public(existing)), self._entry_accounts(self._account_rows(conn, bot), existing)

        return await self.store.atomic(snapshot)

    async def enter(self, bot: str, *, expected=None, expected_accounts=None, allowed=None) -> Record:
        def enter(conn):
            if self.closed:
                raise EmergencyError('紧急改密执行器已停止')
            existing = self._read(conn, bot)
            self._check_transition(existing, expected, allowed)
            rows = self._account_rows(conn, bot)
            accounts = self._entry_accounts(rows, existing)
            if expected_accounts is not None and accounts != expected_accounts:
                raise EmergencyError('要换密码的账号已变化，请重新打开主人菜单确认')
            if existing and existing.get('state') in {'active', 'starting'}:
                if existing.get('phase') != 'interrupted':
                    return existing, False
                versions = dict(accounts)
                for item in existing['accounts']:
                    if item['status'] in {'pending', 'running'}:
                        # Explicit continuation supplies the snapshot for legacy or unstarted items.
                        # A missing row is distinct from an existing row with no version yet.
                        if item['account'] in versions:
                            item['identity_version'] = versions[item['account']]
                        else:
                            item.pop('identity_version', None)
                existing.update(state='active', phase='starting', updated_at=self.clock(), runner=self.runner_id, runner_pid=os.getpid())
                self._save(conn, bot, existing)
                return existing, True
            now = self.clock()
            state = {
                'state': 'active',
                'phase': 'starting',
                'generation': uuid4().hex,
                'accounts': [
                    {'account': account, 'name': name or '', 'status': 'pending', 'task': None, 'identity_version': version}
                    for account, name, version in rows
                ],
                'created_at': now,
                'updated_at': now,
                'notification': 'not_attempted',
                'error': '',
                'exit_requested': False,
                'runner': self.runner_id,
                'runner_pid': os.getpid(),
            }
            self._save(conn, bot, state)
            return state, True

        async def reserve_and_start() -> Record:
            async with self._lock(bot):
                if self.closed:
                    raise EmergencyError('紧急改密执行器已停止')
                # Another connection can initialize as soon as the reservation commits.
                _LIVE_RUNNERS.add((os.getpid(), self.runner_id))
                try:
                    state, start = await self.store.atomic(enter)
                    if start and not self._start(bot, state['generation']):
                        state = await self._interrupt(bot, state['generation']) or state
                except EmergencyError:
                    raise
                except (sqlite3.Error, OSError, RuntimeError, ValueError) as error:
                    # Uncertain entry writes keep member queries paused until an explicit retry.
                    self._fail_closed.add(bot)
                    raise EmergencyError('紧急模式未能保存，成员查询已暂停，请稍后重试') from error
                self._fail_closed.discard(bot)
                self._active_cache[bot] = True
                return self.public(state)

        # SQLite may commit even after the requesting chat or HTTP handler is cancelled.
        if self.closed:
            raise EmergencyError('紧急改密执行器已停止')
        handoff = asyncio.create_task(reserve_and_start())
        self._handoffs.add(handoff)
        handoff.add_done_callback(self._handoffs.discard)
        try:
            return await asyncio.shield(handoff)
        except asyncio.CancelledError:
            with contextlib.suppress(EmergencyError):
                await asyncio.shield(handoff)
            raise

    async def _update(self, bot: str, generation: str, **changes: Any) -> Record:
        def update(conn: sqlite3.Connection) -> Record:
            state = self._read(conn, bot)
            if not state or state.get('generation') != generation or state.get('state') != 'active' or state.get('runner') != self.runner_id:
                raise EmergencyError('紧急模式已变化，请查看后台状态')
            state.update(changes, updated_at=self.clock())
            self._save(conn, bot, state)
            return state

        return dict(await self.store.atomic(update))

    def _guard_account(self, bot: str, generation: str, index: int, conn: sqlite3.Connection) -> None:
        state = self._read(conn, bot)
        if (
            self.closed or not state or state['generation'] != generation or state['state'] != 'active'
            or state['phase'] != 'running' or state.get('runner') != self.runner_id
        ):
            raise EmergencyError('紧急改密已经中断')
        item = state['accounts'][index]
        row = self.store._account_row(conn, bot, item['account'], fields=('identity_version',))
        if not row:
            raise _AccountRemovedError('账号已移除')
        if 'identity_version' not in item or json.loads(row)['identity_version'] != item['identity_version']:
            raise AccountChangedError('账号已变化，请重新选择并确认')

    async def _run(self, bot: str, generation: str) -> None:
        actor = 'emergency:' + generation
        try:
            state = await self._claim_runner(bot, generation)
            for index, item in enumerate(state['accounts']):
                state = await self._get(bot)
                if not state or state.get('state') != 'active' or state.get('generation') != generation:
                    return
                if item.get('status') not in {'pending', 'running'}:
                    continue
                account = item['account']
                try:
                    # Publish the handoff before selecting or confirming the child
                    # task.  A second process can then reject an exit during this
                    # otherwise task-less window.
                    await self._update_item(bot, generation, index, status='running')
                    # A task ID already recorded for this generation is authoritative.
                    # On restart, never create a fresh task for a completed or paused
                    # item; doing so would submit a second password change.
                    guard = partial(self._guard_account, bot, generation, index)
                    task = await self.tasks.get(bot, item['task']) if item.get('task') else None
                    if task is None or task['state'] == 'selected':
                        task = await self.tasks.select(bot, account, actor, guard=guard)
                    await self._update_item(bot, generation, index, task=task['id'], status='running')
                    if task['state'] == 'selected':
                        try:
                            started = await self.tasks.confirm(bot, task['id'], actor, guard=guard)
                        except IntentKeyUnavailableError:
                            # Encryption failed inside the claim transaction, before a worker can start.
                            await self._update_item(bot, generation, index, status='not_submitted', reason=INTENT_KEY_UNAVAILABLE)
                            continue
                    else:
                        started = task
                    worker = self.tasks.workers.get((bot, started['id']))
                    if worker is not None:
                        await asyncio.shield(worker)
                    final = await self.tasks.get(bot, started['id'])
                    outcome = 'success' if final['state'] == 'completed' else final['remote']
                    await self._update_item(bot, generation, index, status=outcome, task=started['id'])
                except AccountChangedError as error:
                    reason = ACCOUNT_REMOVED if isinstance(error, _AccountRemovedError) else ACCOUNT_CHANGED
                    await self._update_item(bot, generation, index, status='not_submitted', reason=reason)
                except TaskError:
                    await self._update_item(bot, generation, index, status='failed')
                except (sqlite3.Error, OSError, RuntimeError):
                    await self._update_item(bot, generation, index, status='failed')
                state = await self._get(bot)
                if not state or state.get('state') != 'active':
                    return
            state = await self._update(bot, generation, phase='complete')
            await self._notify(bot, state)
        except asyncio.CancelledError:
            raise
        except Exception:
            with contextlib.suppress(Exception):
                await self._interrupt(bot, generation, 'runner_failed')

    async def _update_item(self, bot: str, generation: str, index: int, **changes: Any) -> Record:
        def update(conn: sqlite3.Connection) -> Record:
            state = self._read(conn, bot)
            if not state or state.get('generation') != generation or state.get('state') != 'active' or state.get('runner') != self.runner_id:
                raise EmergencyError('紧急模式已变化，请查看后台状态')
            state['accounts'][index].update(changes)
            state['updated_at'] = self.clock()
            self._save(conn, bot, state)
            return state

        return dict(await self.store.atomic(update))

    async def _notify(self, bot: str, state: Record) -> None:
        try:
            view = self.public(state)
            with contextlib.suppress(sqlite3.Error, OSError, RuntimeError):
                view = await self.store.atomic(lambda conn: self._status_view(conn, bot, state))
            status = await asyncio.wait_for(self.notify(bot, view), timeout=10)
            if status not in {'sent', 'failed', 'unknown', 'unavailable'}:
                status = 'unknown'
        except asyncio.CancelledError:
            status = 'unknown'
            raise
        except Exception:
            status = 'unknown'
        with contextlib.suppress(sqlite3.Error, OSError, RuntimeError):
            await self.store.atomic(
                lambda conn: self._save(
                    conn,
                    bot,
                    {**(self._read(conn, bot) or state), 'notification': status, 'updated_at': self.clock()},
                )
            )

    async def exit(self, bot: str, *, expected=None, allowed=None) -> Record:
        async with self._lock(bot):
            if bot in self.runners and not self.runners[bot].done():
                raise EmergencyError('紧急改密仍在进行，请等待所有账号有结果后再退出')
            try:
                result = await self.store.atomic(lambda conn: self._leave_if_idle(conn, bot, expected=expected, allowed=allowed))
            except (sqlite3.Error, OSError, RuntimeError) as error:
                self._fail_closed.add(bot)
                raise EmergencyError('紧急模式退出未能保存，成员查询仍暂停') from error
            self._fail_closed.discard(bot)
            self._active_cache[bot] = False
            return self.public(result)

    def _leave_if_idle(self, conn: sqlite3.Connection, bot: str, *, expected=None, allowed=None) -> Record:
        """CAS-like exit: read state and child task rows under one SQLite transaction."""
        current = self._read(conn, bot)
        self._check_transition(current, expected, allowed)
        if not current or current.get('state') in {'inactive', 'exited'}:
            return current or self.public(None)
        if current.get('phase') in {'starting', 'running'}:
            raise EmergencyError('紧急改密仍在进行，请等待所有账号有结果后再退出')
        if self._has_running_tasks_in_conn(conn, bot, current):
            raise EmergencyError('紧急改密仍在进行，请等待所有账号有结果后再退出')
        current.update(state='exited', phase='exited', exit_requested=True, updated_at=self.clock())
        self._save(conn, bot, current)
        return current

    def _has_running_tasks_in_conn(self, conn: sqlite3.Connection, bot: str, state: Record) -> bool:
        for item in state.get('accounts', []):
            key = item.get('task')
            if not key:
                continue
            try:
                task = self.tasks._read(conn, bot, key)
            except TaskError:
                return True
            if (
                task.get('active') and task.get('state') in {'prepared', 'preparing', 'submitting', 'verifying'}
                and not self.tasks.result_pending_save(bot, task)
            ):
                return True
        return False

    def _status_view(self, conn: sqlite3.Connection, bot: str, state: Record | None) -> Record:
        view = self.public(state)
        view['accounts'] = [self._item_view(conn, bot, item) for item in view['accounts']]
        return view

    def _item_view(self, conn: sqlite3.Connection, bot: str, item: Record) -> Record:
        # Keep the saved outcome for history and use the current child state for owner guidance.
        key = item.get('task')
        try:
            task = self.tasks._read(conn, bot, key) if key else None
        except TaskError:
            task = None
        if not task:
            return {**item, 'verification_status': 'unavailable'} if item.get('status') == 'unknown' else item
        if task['state'] == 'selected':
            return {**item, 'current_status': 'not_submitted'} if item.get('status') == 'running' else item
        if self.tasks.result_pending_save(bot, task):
            return {**item, 'pending_save': True}
        if task['state'] in {'prepared', 'preparing', 'submitting'}:
            return {**item, 'current_status': 'running'}
        if task['remote'] in {'unknown', 'verified_success'}:
            return {
                **item,
                'current_status': 'success' if task['local'] == 'committed' else task['remote'],
                'verification_status': self.tasks.verification_status(bot, task),
            }
        if task['local'] == 'committed':
            return {**item, 'current_status': 'success'}
        return {**item, 'current_status': task['remote']}

    async def status(self, bot: str) -> Record:
        return dict(await self.store.atomic(lambda conn: self._status_view(conn, bot, self._read(conn, bot))))

    async def shutdown(self) -> None:
        self.closed = True
        if self._handoffs:
            await asyncio.gather(*self._handoffs, return_exceptions=True)
        runners = dict(self.runners)
        for runner in runners.values():
            runner.cancel()
        if runners:
            await asyncio.gather(*runners.values(), return_exceptions=True)
            # A runner may have been cancelled before its coroutine started.
            await asyncio.gather(*(self._interrupt(bot) for bot in runners), return_exceptions=True)
        _LIVE_RUNNERS.discard((os.getpid(), self.runner_id))
