"""Per-account cron and confirmed-delivery timers, using the existing password task service."""

import asyncio
import json
import re
import sqlite3
from contextlib import suppress
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import CroniterBadDateError, croniter

from core.base.logger import PLUGIN, get_logger

from .password_tasks import TaskError, account_digest
from .storage import ROTATION_COLLECTION, ExtensionStore

log = get_logger(PLUGIN, '忍者必须死3')
DEFAULTS = {'cron_enabled': False, 'cron': '', 'timezone': 'Asia/Shanghai', 'after_query_enabled': False, 'delay_minutes': 10}
SWITCHES = ('cron_enabled', 'after_query_enabled')
POLL_SECONDS = 5
DELIVERY_LEASE = 600
CRON_FIELD = re.compile(r'(?:[0-9*/,-]|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|mon|tue|wed|thu|fri|sat|sun)+', re.I | re.ASCII)


class CronRequiredError(TaskError):
    """The account needs a valid schedule before enabling timed rotation."""


def valid_cron(fields):
    return len(fields) == 5 and all(CRON_FIELD.fullmatch(field) for field in fields) and croniter.is_valid(' '.join(fields))


def settings_patch(data):
    if not isinstance(data, dict) or not data or set(data) - DEFAULTS.keys():
        raise TaskError('自动改密设置字段无效')
    for field in SWITCHES:
        if field in data and type(data[field]) is not bool:
            raise TaskError('自动改密开关须为布尔值')
    if 'delay_minutes' in data and (type(data['delay_minutes']) is not int or not 1 <= data['delay_minutes'] <= 525600):
        raise TaskError('延时须为 1 至 525600 分钟的整数')
    if 'cron' in data:
        expression = data['cron']
        if not isinstance(expression, str) or len(expression) > 256:
            raise TaskError('cron 须为五段时间表达式')
        fields = expression.split()
        if fields and not valid_cron(fields):
            raise TaskError('cron 须为有效的五段时间表达式')
        data = {**data, 'cron': ' '.join(fields)}
    if 'timezone' in data:
        zone = data['timezone']
        if not isinstance(zone, str) or not 1 <= len(zone) <= 128:
            raise TaskError('时区须为有效的 IANA 名称，例如 Asia/Shanghai')
        try:
            ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError):
            raise TaskError('时区须为有效的 IANA 名称，例如 Asia/Shanghai') from None
    return data


def credential_digest(record):
    return account_digest(json.dumps((record['login'], record['password'])))


class PasswordRotation:
    def __init__(self, store, tasks, *, available, clock):
        self.store = store
        self.tasks = tasks
        self.available = available
        self.clock = clock
        self.started_at = clock()
        self.receipts = {}
        self.stop = asyncio.Event()
        self.worker = None

    @staticmethod
    def _read(conn, bot, account):
        row = conn.execute('SELECT payload FROM extension_records WHERE bot=? AND collection=? AND id=?', (bot, ROTATION_COLLECTION, account)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _write(conn, bot, account, state):
        conn.execute(
            'INSERT INTO extension_records VALUES (?,?,?,?) ON CONFLICT(bot,collection,id) DO UPDATE SET payload=excluded.payload',
            (bot, ROTATION_COLLECTION, account, json.dumps(state)),
        )

    def _update_settings(self, state, changes):
        old = state['settings']
        new = {**old, **changes}
        if new['cron_enabled'] and (
            not new['cron'] or (changes.get('cron_enabled') is True and not valid_cron(new['cron'].split()))
        ):
            raise CronRequiredError('开启定时改密前请填写五段 cron')
        if any(new[field] != old[field] for field in ('cron_enabled', 'cron', 'timezone')):
            state['cron_since'] = self.clock()
            state.pop('deferred_cron', None)
        if not new['after_query_enabled']:
            if state.pop('pending', None) and 'deferred_cron' in state:
                state['deferred_cron'] = self.clock()
            for flight in state.get('inflight', {}).values():
                flight['after_query'] = False
        state['settings'] = new

    async def settings(self, bot, account, changes=None):
        if changes is not None:
            changes = settings_patch(changes)

        def read_or_update(conn):
            row = self.store._account_row(conn, bot, account)
            if not row:
                return None
            record = json.loads(row)
            state = self._read(conn, bot, account) or {'settings': dict(DEFAULTS)}
            if changes is not None:
                self._update_settings(state, changes)
                self._write(conn, bot, account, state)
            pending = self._pending(state, record)
            return {**state['settings'], 'pending_at': pending['at'] if pending else None}

        return await self.store.atomic(read_or_update)

    async def switches(self, bot, account, change=None, *, allowed):
        """Read display fields and optionally set one switch in the same transaction."""
        if change is not None:
            field, enabled, expect_digest = change
            if field not in SWITCHES:
                raise TaskError('自动改密开关无效')
            changes = settings_patch({field: enabled})

        def read_or_update(conn):
            row = self.store._account_row(conn, bot, account, fields=('name', 'enabled', 'identity_version'))
            if not row:
                return None
            record = json.loads(row)
            # The original account ID is unique. A login replacement advances its identity version.
            digest = account_digest(record['identity_version'] or account)
            if change is not None and digest != expect_digest:
                return None
            state = self._read(conn, bot, account) or {'settings': dict(DEFAULTS)}
            write = change is not None and record['enabled']
            if write:
                self._update_settings(state, changes)
            # Owner configuration is published separately from SQLite. This final check
            # authorizes the in-flight transaction immediately before its synchronous write.
            if not allowed():
                return None
            if write:
                self._write(conn, bot, account, state)
            return record['name'], bool(record['enabled']), {field: state['settings'][field] for field in SWITCHES}, digest

        return await self.store.atomic(read_or_update)

    @staticmethod
    def _pending(state, record):
        pending = state.get('pending')
        if pending and state['settings']['after_query_enabled'] and pending['digest'] == credential_digest(record):
            return pending
        return None

    async def prepare_delivery(self, bot, record):
        """Reserve only the password message. A reload can see this while QQ is responding."""
        account = record['id']
        state = await self.store.get(bot, ROTATION_COLLECTION, account)
        if not self._tracks_delivery(state):
            return None
        token = uuid4().hex
        digest = credential_digest(record)

        def prepare(conn):
            state = self._read(conn, bot, account)
            if not self._tracks_delivery(state):
                return None
            row = self.store._account_row(conn, bot, account)
            if not row or credential_digest(json.loads(row)) != digest:
                return None
            now = self.clock()
            flights = self._flights(state, now)
            flights[token] = {'expires_at': now + DELIVERY_LEASE, 'digest': digest, 'after_query': state['settings']['after_query_enabled']}
            state['inflight'] = flights
            self._write(conn, bot, account, state)
            return token

        return await self.store.atomic(prepare)

    @staticmethod
    def _tracks_delivery(state):
        return state is not None and (state['settings']['cron_enabled'] or state['settings']['after_query_enabled'])

    @staticmethod
    def _flights(state, now):
        return {token: flight for token, flight in state.get('inflight', {}).items() if flight['expires_at'] > now}

    async def finish_delivery(self, bot, account, token, sent):
        self.receipts[(bot, account, token)] = self.clock() if sent else None
        await self._record_delivery(bot, account, token)

    async def _record_delivery(self, bot, account, token):
        key = (bot, account, token)
        sent_at = self.receipts[key]

        def settle(conn):
            state = self._read(conn, bot, account)
            if not state or not (flight := state.get('inflight', {}).pop(token, None)):
                return
            pending = state.get('pending')
            if sent_at is not None and flight['after_query'] and (not pending or sent_at >= pending['sent_at']):
                deadline = sent_at + 60 * state['settings']['delay_minutes']
                state['pending'] = {'digest': flight['digest'], 'sent_at': sent_at, 'at': deadline}
                if 'deferred_cron' in state:
                    state['deferred_cron'] = deadline
            self._write(conn, bot, account, state)

        try:
            await self.store.atomic(settle)
        except (RuntimeError, sqlite3.Error, OSError):
            if not self.stop.is_set():
                raise
            # An in-flight QQ request can settle after its plugin instance unloads.
            store = ExtensionStore(self.store.path)
            try:
                for retry_delay in (0.2, 0.5):
                    try:
                        await store.atomic(settle)
                        break
                    except (sqlite3.Error, OSError):
                        await asyncio.sleep(retry_delay)
                else:
                    await store.atomic(settle)
            finally:
                store.close()
        self.receipts.pop(key, None)

    def _cron_slot(self, state, now):
        settings = state['settings']
        slot = int(now // 60) * 60
        if not settings['cron_enabled'] or slot < max(self.started_at, state.get('cron_since', 0)) or slot <= state.get('last_cron', -1):
            return None
        # Match the local wall-clock minute, but deduplicate using the absolute instant.
        local = datetime.fromtimestamp(slot, ZoneInfo(settings['timezone'])).replace(tzinfo=None)
        try:
            return slot if croniter.match(settings['cron'], local, precision_in_seconds=1) else None
        except CroniterBadDateError:
            return None

    def _consume(self, conn, bot, record):
        account = record['id']
        state = self._read(conn, bot, account)
        if not state or not record['enabled'] or self.stop.is_set() or not self.available(bot):
            return None
        now = self.clock()
        slot = self._cron_slot(state, now)
        pending = self._pending(state, record)
        inflight = self._flights(state, now)
        waiting = pending is not None and pending['at'] > now
        if slot is not None:
            state['last_cron'] = slot
            state['deferred_cron'] = pending['at'] if waiting else now
        cron_due = state.get('deferred_cron', float('inf')) <= now
        ready = pending is not None and not waiting
        trigger = None
        if not inflight and not waiting and (ready or cron_due):
            trigger = 'after_query' if ready else 'cron'
            state.pop('deferred_cron', None)
            state.pop('pending', None)
        if slot is not None or trigger:
            state['inflight'] = inflight
            self._write(conn, bot, account, state)
        return trigger

    async def tick(self):
        for entry in await self.store._rotation_records():
            if self.stop.is_set():
                return
            bot, account, state = entry['bot'], entry['account'], entry['state']
            try:
                for receipt_bot, receipt_account, token in tuple(self.receipts):
                    if (receipt_bot, receipt_account) == (bot, account) and (bot, account, token) in self.receipts:
                        await self._record_delivery(bot, account, token)
                now = self.clock()
                pending = state.get('pending')
                cron_due = state.get('deferred_cron', float('inf')) <= now
                if self._cron_slot(state, now) is None and not (cron_due or pending and pending['at'] <= now):
                    continue
                if self.available(bot):
                    await self.tasks.start_automatic(bot, account, lambda conn, record, bot=bot: self._consume(conn, bot, record))
            except (KeyError, TypeError, ValueError, RuntimeError, sqlite3.Error, OSError) as error:
                log.warning('忍3 自动改密未开始 bot=%s account=%s error=%s', bot, account, type(error).__name__)

    def start(self):
        self.worker = asyncio.create_task(self._run())

    async def _run(self):
        while not self.stop.is_set():
            try:
                await self.tick()
            except (RuntimeError, sqlite3.Error, OSError) as error:
                log.warning('忍3 自动改密调度暂不可用: %s', type(error).__name__)
            with suppress(TimeoutError):
                await asyncio.wait_for(self.stop.wait(), timeout=POLL_SECONDS)

    async def shutdown(self):
        self.stop.set()
        if self.worker is not None:
            await self.worker
