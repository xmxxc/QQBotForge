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
from typing import Any, NamedTuple, cast
from uuid import uuid4

from .password_tasks import AccountChangedError, IntentKeyUnavailableError, PasswordTasks, TaskError
from .storage import ExtensionStore

Record = dict[str, Any]
Scope = str | tuple[str, str]


class _GroupVersion(NamedTuple):
    identity: str | None
    account_scope: str | None
    group_scope: str | None


def _target_fields(version, shared=None):
    if isinstance(version, _GroupVersion):
        return {
            'identity_version': version.identity,
            'account_scope': version.account_scope,
            'group_scope': version.group_scope,
            'shared': sorted(shared),
        }
    return {'identity_version': version}


def _scope(bot: str, group: str | None) -> Scope:
    return bot if group is None else (bot, group)


def _scope_key(scope: Scope) -> tuple[str, str]:
    return (scope, 'state') if isinstance(scope, str) else (scope[0], 'group:' + scope[1])


def _scopes(conn, bot):
    for key, raw in conn.execute('SELECT id,payload FROM ninja3_emergency WHERE bot=?', (bot,)):
        if key == 'state' or key.startswith('group:'):
            yield (bot if key == 'state' else (bot, key[6:])), json.loads(raw)


PUBLIC_FIELDS = ('state', 'phase', 'generation', 'accounts', 'created_at', 'updated_at', 'notification', 'error', 'exit_requested')
PUBLIC_ACCOUNT_FIELDS = ('account', 'name', 'status', 'task', 'reason')
INTENT_KEY_UNAVAILABLE = 'intent_key_unavailable'
ACCOUNT_CHANGED = 'account_changed'
ACCOUNT_REMOVED = 'account_removed'
ACCOUNT_SCOPE_CHANGED = 'account_scope_changed'
NO_GROUP_ENTRY_ACCOUNTS = '本群暂无开放账号，无法开启或继续本群紧急模式'
_LIVE_RUNNERS: set[tuple[int, str]] = set()


class EmergencyError(ValueError):
    """Safe, owner-facing emergency mode errors."""


class EmergencyNoAccountsError(EmergencyError):
    """A delegated entry requires at least one open and enabled account."""


class EmergencyAccountsChangedError(EmergencyError):
    """The confirmed emergency account snapshot is stale."""


class _TaskLinkedError(TaskError):
    def __init__(self, key):
        self.key = key


class _AuthorizationLostError(EmergencyError):
    """A group request lost its authority before submission."""


class _AccountScopeChangedError(AccountChangedError):
    """The account is no longer enabled in scope or has a new shared impact."""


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
        self.runners: dict[Scope, asyncio.Task[None]] = {}
        self._handoffs: set[asyncio.Task[Record]] = set()
        self.closed = False
        self._fail_closed: set[Scope] = set()
        self._locks: dict[Scope, asyncio.Lock] = {}
        self._authority: dict[Scope, Callable[[], bool]] = {}
        self.runner_id = uuid4().hex

    @staticmethod
    def _read(conn: sqlite3.Connection, scope: Scope) -> Record | None:
        row = conn.execute('SELECT payload FROM ninja3_emergency WHERE bot=? AND id=?', _scope_key(scope)).fetchone()
        return dict(json.loads(row[0])) if row else None

    @staticmethod
    def _save(conn: sqlite3.Connection, scope: Scope, state: Record) -> None:
        conn.execute(
            'INSERT INTO ninja3_emergency(bot,id,payload) VALUES(?,?,?) ON CONFLICT(bot,id) DO UPDATE SET payload=excluded.payload',
            (*_scope_key(scope), json.dumps(state, ensure_ascii=False)),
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

    def current(self, bot: str, group: str | None = None) -> bool:
        """Synchronous member query gate for the Bot and optional group."""
        scope = _scope(bot, group)
        if self.closed or bot in self._fail_closed or scope in self._fail_closed:
            return False
        try:
            with closing(self._read_only()) as conn:
                keys = (_scope_key(bot)[1], _scope_key(scope)[1])
                rows = conn.execute('SELECT payload FROM ninja3_emergency WHERE bot=? AND id IN (?,?)', (bot, *keys))
                return all(json.loads(raw)['state'] in {'inactive', 'exited'} for (raw,) in rows)
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
            return False

    def active(self, bot: str) -> bool:
        return not self.current(bot)

    async def initialize(self) -> None:
        def setup(conn: sqlite3.Connection) -> None:
            conn.execute('CREATE TABLE IF NOT EXISTS ninja3_emergency (bot TEXT NOT NULL,id TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(bot,id))')
            for (bot,) in conn.execute('SELECT DISTINCT bot FROM ninja3_emergency').fetchall():
                for scope, state in list(_scopes(conn, bot)):
                    if state.get('state') in {'active', 'starting'} and state.get('phase') in {'starting', 'running'} and not self._runner_live(state):
                        self._mark_interrupted(conn, scope, state, 'interrupted')

        await self.store.atomic(setup)

    def _lock(self, bot: Scope) -> asyncio.Lock:
        return self._locks.setdefault(bot, asyncio.Lock())

    async def _get(self, bot: Scope) -> Record | None:
        return cast(Record | None, await self.store.atomic(lambda conn: self._read(conn, bot)))

    def _start(self, bot: Scope, generation: str) -> bool:
        previous = self.runners.get(bot)
        if self.closed or (previous is not None and not previous.done()):
            return False
        runner = asyncio.create_task(self._run(bot, generation))
        self.runners[bot] = runner

        def finished(done: asyncio.Task[None]) -> None:
            if self.runners.get(bot) is done:
                self.runners.pop(bot, None)
                self._authority.pop(bot, None)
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

    def _mark_interrupted(self, conn: sqlite3.Connection, bot: Scope, state: Record, error: str) -> None:
        state.update(runner=None, runner_pid=None, phase='interrupted', error=error, updated_at=self.clock())
        for item in state['accounts']:
            if item.get('status') == 'running' and not item.get('task'):
                item['status'] = 'pending'
        self._save(conn, bot, state)

    async def _interrupt(self, bot: Scope, generation: str | None = None, error: str = 'interrupted') -> Record | None:
        def interrupt(conn: sqlite3.Connection) -> Record | None:
            state = self._read(conn, bot)
            if (
                state
                and state.get('runner') == self.runner_id
                and state['phase'] in {'starting', 'running'}
                and (generation is None or state['generation'] == generation)
            ):
                self._mark_interrupted(conn, bot, state, error)
            return state

        return cast(Record | None, await self.store.atomic(interrupt))

    async def _claim_runner(self, bot: Scope, generation: str) -> Record:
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
        # Keep cards valid as this round progresses. Interruption changes
        # the available actions. _leave_if_idle still checks for running
        # work under the write lock before lifting the pause.
        phase = state['phase']
        if state['state'] == 'active' and phase in {'starting', 'running', 'complete'}:
            phase = None
        return state['generation'], state['state'], phase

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

    @staticmethod
    def _open_groups(conn, bot):
        return dict(
            conn.execute(
                "SELECT id,json_extract(payload,'$.scope_version') FROM extension_records "
                "WHERE bot=? AND collection='groups' AND json_extract(payload,'$.enabled')=1", (bot,)
            )
        )

    def _group_rows(self, conn, bot, group):
        opened = self._open_groups(conn, bot)
        if group not in opened:
            return []
        return [
            (key, name, _GroupVersion(version, account_scope, opened[group]), frozenset((opened.keys() & json.loads(groups)) - {group}))
            for key, name, version, account_scope, groups in conn.execute(
                "SELECT id,json_extract(payload,'$.name'),json_extract(payload,'$.identity_version'),"
                "json_extract(payload,'$.scope_version'),coalesce(json_extract(payload,'$.open_groups'),'[]') FROM extension_records "
                "WHERE bot=? AND collection='accounts' AND json_extract(payload,'$.enabled')=1 ORDER BY rowid",
                (bot,),
            )
            if group in json.loads(groups)
        ]

    def _entry_snapshot(self, conn, bot, group, existing, *, require_accounts=False):
        if group is None:
            rows = self._account_rows(conn, bot)
            return rows, self._entry_accounts(rows, existing)
        rows = self._group_rows(conn, bot, group)
        if require_accounts and not rows:
            raise EmergencyNoAccountsError(NO_GROUP_ENTRY_ACCOUNTS)
        if existing and existing['state'] == 'active':
            pending = {item['account']: item for item in existing['accounts'] if item['status'] in {'running', 'pending'}}
            rows = [row for row in rows if row[0] in pending and row[2].identity == pending[row[0]]['identity_version']]
        return rows, frozenset((key, version, shared) for key, _, version, shared in rows)

    async def review_entry(self, bot, *, group=None, require_accounts=False):
        def snapshot(conn):
            existing = self._read(conn, _scope(bot, group))
            _, accounts = self._entry_snapshot(conn, bot, group, existing, require_accounts=require_accounts)
            return self.transition_state(self.public(existing)), accounts

        return await self.store.atomic(snapshot)

    async def enter(self, bot: str, *, group=None, expected=None, expected_accounts=None, allowed=None, require_accounts=False) -> Record:
        scope = _scope(bot, group)
        if group is not None and (expected is None or expected_accounts is None or allowed is None):
            raise EmergencyError('请先确认本群紧急模式操作')

        def enter(conn):
            if self.closed:
                raise EmergencyError('紧急改密执行器已停止')
            existing = self._read(conn, scope)
            self._check_transition(existing, expected, allowed)
            if group is not None and group not in self._open_groups(conn, bot):
                raise EmergencyError('本群查询已关闭，无法开启或继续本群紧急模式')
            rows, accounts = self._entry_snapshot(conn, bot, group, existing, require_accounts=require_accounts)
            if expected_accounts is not None and accounts != expected_accounts:
                raise EmergencyAccountsChangedError('要换密码的账号已变化，请重新打开主人菜单确认')
            if existing and existing.get('state') in {'active', 'starting'}:
                if existing.get('phase') != 'interrupted':
                    return existing, False
                versions = {row[0]: row[1:] for row in accounts}
                for item in existing['accounts']:
                    if item['status'] in {'pending', 'running'}:
                        # Explicit continuation supplies the snapshot for legacy or unstarted items.
                        # A missing row is distinct from an existing row with no version yet.
                        if item['account'] in versions:
                            item.update(_target_fields(*versions[item['account']]))
                        elif group is None:
                            item.pop('identity_version', None)
                existing.update(state='active', phase='starting', error='', updated_at=self.clock(), runner=self.runner_id, runner_pid=os.getpid(), resumed=True)
                if group is not None:
                    # An unused card from a previous interrupted attempt must stay stale.
                    existing['generation'] = uuid4().hex
                self._save(conn, scope, existing)
                return existing, True
            now = self.clock()
            state = {
                'state': 'active',
                'phase': 'starting',
                'generation': uuid4().hex,
                'accounts': [
                    {
                        'account': account,
                        'name': name or '',
                        'status': 'pending',
                        'task': None,
                        **_target_fields(version, *shared),
                    }
                    for account, name, version, *shared in rows
                ],
                'created_at': now,
                'updated_at': now,
                'notification': 'not_attempted',
                'error': '',
                'exit_requested': False,
                'runner': self.runner_id,
                'runner_pid': os.getpid(),
            }
            for item in state['accounts']:
                item['task'] = self._overlap_task(conn, bot, item)
            self._save(conn, scope, state)
            return state, True

        async def reserve_and_start() -> Record:
            async with self._lock(scope):
                if self.closed:
                    raise EmergencyError('紧急改密执行器已停止')
                # Another connection can initialize as soon as the reservation commits.
                _LIVE_RUNNERS.add((os.getpid(), self.runner_id))
                try:
                    state, start = await self.store.atomic(enter)
                    if start:
                        if group is not None:
                            self._authority[scope] = allowed
                        if not self._start(scope, state['generation']):
                            state = await self._interrupt(scope, state['generation']) or state
                except EmergencyError:
                    raise
                except (sqlite3.Error, OSError, RuntimeError, ValueError) as error:
                    # Uncertain entry writes keep member queries paused until an explicit retry.
                    self._fail_closed.add(scope)
                    raise EmergencyError('紧急模式未能保存，成员查询已暂停，请稍后重试') from error
                self._fail_closed.discard(scope)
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

    async def _update(self, bot: Scope, generation: str, **changes: Any) -> Record:
        def update(conn: sqlite3.Connection) -> Record:
            state = self._read(conn, bot)
            if not state or state.get('generation') != generation or state.get('state') != 'active' or state.get('runner') != self.runner_id:
                raise EmergencyError('紧急模式已变化，请查看后台状态')
            state.update(changes, updated_at=self.clock())
            self._save(conn, bot, state)
            return state

        return dict(await self.store.atomic(update))

    def _overlap_task(self, conn, bot, item):
        account = item['account']
        active = conn.execute('SELECT id FROM ninja3_password_tasks WHERE bot=? AND account=? AND active=1', (bot, account)).fetchone()
        if active:
            return active[0]
        for _, other in _scopes(conn, bot):
            if other['state'] != 'active' or other['phase'] not in {'starting', 'running'}:
                continue
            for target in other['accounts']:
                if target['account'] != account or target.get('identity_version') != item['identity_version'] or not target.get('task'):
                    continue
                task = self.tasks._read(conn, bot, target['task'])
                if task['state'] == 'completed':
                    row = self.store._account_row(conn, bot, account, fields=('login', 'password'))
                    if row and self.tasks.committed_credentials_match(bot, task, json.loads(row)):
                        return task['id']
        return None

    def _group_authorized(self, scope):
        if isinstance(scope, str):
            return True
        allowed = self._authority.get(scope)
        return allowed is not None and allowed()

    def _guard_account(self, scope: Scope, generation: str, index: int, conn: sqlite3.Connection, selected=None) -> None:
        state = self._read(conn, scope)
        if (
            self.closed
            or not state
            or state['generation'] != generation
            or state['state'] != 'active'
            or state['phase'] != 'running'
            or state.get('runner') != self.runner_id
        ):
            raise EmergencyError('紧急改密已经中断')
        if not self._group_authorized(scope):
            raise _AuthorizationLostError('本群紧急模式操作资格已变化')
        item = state['accounts'][index]
        if selected is not None and item.get('task') not in {None, selected}:
            raise _TaskLinkedError(item['task'])
        self._check_item(conn, scope, item)

    def _check_item(self, conn, scope, item):
        bot, _ = _scope_key(scope)
        row = self.store._account_row(conn, bot, item['account'], fields=('identity_version', 'enabled', 'open_groups', 'scope_version'))
        if not row:
            raise _AccountRemovedError('账号已移除')
        account = json.loads(row)
        if 'identity_version' not in item or account['identity_version'] != item['identity_version']:
            raise AccountChangedError('账号已变化，请重新选择并确认')
        if isinstance(scope, tuple):
            group = scope[1]
            opened = self._open_groups(conn, bot)
            groups = opened.keys() & (account['open_groups'] or [])
            shared, confirmed = groups - {group}, set(item['shared'])
            # Removing another group must not cancel this group's shared task.
            # An identical scope with a different version may have closed and reopened.
            if (
                not account['enabled']
                or group not in groups
                or shared - confirmed
                or opened[group] != item.get('group_scope')
                or (shared == confirmed and account['scope_version'] != item.get('account_scope'))
            ):
                raise _AccountScopeChangedError('账号开放或共享范围已变化')

    def _link(self, scope, conn, task):
        """Link every overlapping round before the password task can submit.

        An interrupted round in the same batch is still a persistent target: it must
        adopt the shared task ID so a later resume verifies the same intent instead of
        submitting a second password change. Only the currently authorized scopes may
        submit; the linked interrupted rounds simply record the association.
        """
        bot, _ = _scope_key(scope)
        for target, state in list(_scopes(conn, bot)):
            if state['state'] != 'active' or state['phase'] not in {'starting', 'running', 'interrupted'}:
                continue
            for item in state['accounts']:
                if item['account'] != task['account'] or item['status'] not in {'pending', 'running'}:
                    continue
                if item.get('task') and self.tasks._read(conn, bot, item['task'])['state'] != 'selected':
                    continue
                try:
                    self._check_item(conn, target, item)
                except AccountChangedError:
                    continue
                item['task'] = task['id']
                self._save(conn, target, state)

    @staticmethod
    def _account_change_reason(error):
        if isinstance(error, _AccountRemovedError):
            return ACCOUNT_REMOVED
        if isinstance(error, _AccountScopeChangedError):
            return ACCOUNT_SCOPE_CHANGED
        return ACCOUNT_CHANGED

    def _can_submit(self, conn, submitting, *, bot, key):
        if self.closed:
            return False
        eligible = False
        for scope, state in list(_scopes(conn, bot)):
            if state['state'] != 'active' or state['phase'] not in {'starting', 'running', 'interrupted'}:
                continue
            for item in state['accounts']:
                if item.get('task') != key or item['status'] not in {'pending', 'running'}:
                    continue
                try:
                    self._check_item(conn, scope, item)
                except AccountChangedError as error:
                    if submitting:
                        item.update(status='not_submitted', reason=self._account_change_reason(error))
                        state['updated_at'] = self.clock()
                        self._save(conn, scope, state)
                else:
                    if state['phase'] != 'interrupted' and self._group_authorized(scope):
                        eligible = True
        return eligible

    async def _run(self, scope: Scope, generation: str) -> None:
        bot, _ = _scope_key(scope)
        actor = 'emergency:' + generation
        try:
            initial = await self._claim_runner(scope, generation)
            for index in range(len(initial['accounts'])):
                state = await self._get(scope)
                if not state or state['state'] != 'active' or state['generation'] != generation:
                    return
                item = state['accounts'][index]
                if item['status'] not in {'pending', 'running'}:
                    continue
                try:
                    item = (await self._update_item(scope, generation, index, status='running'))['accounts'][index]
                    if item['status'] != 'running':
                        continue
                    guard = partial(self._guard_account, scope, generation, index)
                    task = await self.tasks.get(bot, item['task']) if item.get('task') else None
                    if task and task['state'] == 'released' and task['error'] == 'emergency_scope_changed' and initial.get('resumed'):
                        await self._update_item(scope, generation, index, task=None)
                        task = None
                    if task is None or task['state'] == 'selected':
                        task = await self.tasks.select(bot, item['account'], actor, guard=guard)
                        item = (await self._update_item(scope, generation, index, selection=task['id']))['accounts'][index]
                        if item['task'] != task['id']:
                            task = await self.tasks.get(bot, item['task'])
                    if task['state'] == 'selected':
                        key = task['id']
                        try:
                            task = await self.tasks.confirm(
                                bot,
                                key,
                                actor,
                                guard=partial(guard, selected=key),
                                on_claim=partial(self._link, scope),
                                start_guard=partial(self._can_submit, bot=bot, key=key),
                            )
                        except _TaskLinkedError as linked:
                            task = await self.tasks.get(bot, linked.key)
                        except (sqlite3.Error, OSError, RuntimeError):
                            if await self._record_unclaimed_failure(scope, generation, index, key):
                                continue
                            raise
                    await self._update_item(scope, generation, index, selection=task['id'])
                    if initial.get('resumed') and task['state'] == 'paused':
                        key = task['id']
                        if task['error'] == 'interrupted' and task['remote'] == 'not_submitted':
                            await self.tasks.resume_interrupted_emergency(bot, key, guard=guard, start_guard=partial(self._can_submit, bot=bot, key=key))
                        elif task['remote'] == 'unknown':
                            # The original submission already crossed the commit point.
                            # The task service enforces its durable verification budget.
                            await self.store.atomic(guard)
                            with contextlib.suppress(TaskError):
                                await self.tasks.verify(bot, key)
                    worker = self.tasks.workers.get((bot, task['id']))
                    if worker is not None:
                        await asyncio.shield(worker)
                    final = await self.tasks.get(bot, task['id'])
                    if final['error'] == 'emergency_scope_changed':
                        await self._update_item(scope, generation, index, task=None)
                    if final['remote'] == 'not_submitted':
                        await self.store.atomic(guard)
                    elif not self._group_authorized(scope):
                        raise _AuthorizationLostError('本群紧急模式操作资格已变化')
                    outcome = 'success' if final['state'] == 'completed' else final['remote']
                    await self._update_item(scope, generation, index, status=outcome)
                except IntentKeyUnavailableError:
                    await self._update_item(scope, generation, index, status='not_submitted', reason=INTENT_KEY_UNAVAILABLE)
                except AccountChangedError as error:
                    await self._update_item(scope, generation, index, status='not_submitted', reason=self._account_change_reason(error))
                except TaskError:
                    await self._update_item(scope, generation, index, status='failed')
            state = await self._update(scope, generation, phase='complete')
            await self._notify(scope, state)
        except asyncio.CancelledError:
            raise
        except _AuthorizationLostError:
            with contextlib.suppress(sqlite3.Error, OSError, RuntimeError):
                await self._interrupt(scope, generation, 'authority_lost')
        except Exception:
            with contextlib.suppress(Exception):
                await self._interrupt(scope, generation, 'runner_failed')

    async def _record_unclaimed_failure(self, scope: Scope, generation: str, index: int, key: str) -> bool:
        def record(conn):
            state = self._read(conn, scope)
            if not state or state['generation'] != generation or state.get('runner') != self.runner_id:
                return False
            item = state['accounts'][index]
            if item.get('task') != key or self.tasks._read(conn, _scope_key(scope)[0], key)['state'] != 'selected':
                return False
            # A selected task has no durable intent and cannot have submitted.
            item['status'] = 'failed'
            state['updated_at'] = self.clock()
            self._save(conn, scope, state)
            return True

        return bool(await self.store.atomic(record))

    async def _update_item(self, bot: Scope, generation: str, index: int, *, selection=None, **changes: Any) -> Record:
        def update(conn: sqlite3.Connection) -> Record:
            state = self._read(conn, bot)
            if not state or state.get('generation') != generation or state.get('state') != 'active' or state.get('runner') != self.runner_id:
                raise EmergencyError('紧急模式已变化，请查看后台状态')
            item = state['accounts'][index]
            if item['status'] == 'not_submitted' and item.get('reason') in {ACCOUNT_CHANGED, ACCOUNT_REMOVED, ACCOUNT_SCOPE_CHANGED}:
                return state
            if selection is not None and (not item.get('task') or self.tasks._read(conn, _scope_key(bot)[0], item['task'])['state'] == 'selected'):
                item['task'] = selection
            item.update(changes)
            state['updated_at'] = self.clock()
            self._save(conn, bot, state)
            return state

        return dict(await self.store.atomic(update))

    async def _notify(self, scope: Scope, state: Record) -> None:
        bot, _ = _scope_key(scope)
        try:
            view = self.public(state)
            with contextlib.suppress(sqlite3.Error, OSError, RuntimeError):
                view = await self.store.atomic(lambda conn: self._status_view(conn, bot, state))
            if isinstance(scope, tuple):
                view['group'] = scope[1]
            status = await asyncio.wait_for(self.notify(bot, view), timeout=10)
            if status not in {'sent', 'failed', 'unknown', 'unavailable'}:
                status = 'unknown'
        except asyncio.CancelledError:
            status = 'unknown'
            raise
        except Exception:
            status = 'unknown'

        def record_notification(conn):
            current = self._read(conn, scope)
            if current and current['generation'] == state['generation']:
                self._save(conn, scope, {**current, 'notification': status, 'updated_at': self.clock()})

        with contextlib.suppress(sqlite3.Error, OSError, RuntimeError):
            await self.store.atomic(record_notification)

    async def exit(self, bot: str, *, group=None, expected=None, allowed=None) -> Record:
        scope = _scope(bot, group)
        if group is not None and (expected is None or allowed is None):
            raise EmergencyError('请先确认退出本群紧急模式')
        async with self._lock(scope):
            try:
                result = await self.store.atomic(lambda conn: self._leave_if_idle(conn, scope, expected=expected, allowed=allowed))
            except (sqlite3.Error, OSError, RuntimeError) as error:
                self._fail_closed.add(scope)
                raise EmergencyError('紧急模式退出未能保存，成员查询仍暂停') from error
            self._fail_closed.discard(scope)
            self._authority.pop(scope, None)
            return self.public(result)

    def _leave_if_idle(self, conn: sqlite3.Connection, scope: Scope, *, expected=None, allowed=None) -> Record:
        """Read the scope and child task rows under one SQLite transaction."""
        current = self._read(conn, scope)
        self._check_transition(current, expected, allowed)
        if not current or current.get('state') in {'inactive', 'exited'}:
            return current or self.public(None)
        if current.get('phase') in {'starting', 'running'} or self._has_running_tasks_in_conn(conn, _scope_key(scope)[0], current):
            raise EmergencyError('本次紧急改密仍在进行或核验，请稍后查看状态再退出')
        current.update(state='exited', phase='exited', exit_requested=True, updated_at=self.clock())
        self._save(conn, scope, current)
        return current

    async def review_exit(self, bot: str):
        """Return the current global transition and progress if exit is blocked."""
        def review(conn):
            state = self._read(conn, bot)
            view = self.public(state)
            progress = None
            if state and state['state'] in {'active', 'starting'} and (
                state['phase'] in {'starting', 'running'} or self._has_running_tasks_in_conn(conn, bot, state)
            ):
                total = len(view['accounts'])
                recorded = sum(item['status'] not in {'pending', 'running'} for item in view['accounts'])
                progress = f'已记录 {recorded}/{total} 项处理结果'
            return self.transition_state(view), progress

        return await self.store.atomic(review)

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
                task.get('active')
                and task.get('state') in {'prepared', 'preparing', 'submitting', 'verifying'}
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
        if item['status'] == 'not_submitted' and item.get('reason') in {ACCOUNT_CHANGED, ACCOUNT_REMOVED, ACCOUNT_SCOPE_CHANGED}:
            return item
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

    async def status(self, bot: str, *, group=None) -> Record:
        return dict(await self.store.atomic(lambda conn: self._status_view(conn, bot, self._read(conn, _scope(bot, group)))))

    async def confirmed_status(self, bot: str, *, group=None) -> Record:
        """Distinguish a saved state from a write whose outcome is uncertain."""
        record = await self.status(bot, group=group)
        if self.closed or _scope(bot, group) in self._fail_closed:
            raise EmergencyError('紧急模式状态暂不可读，请重试')
        return record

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
