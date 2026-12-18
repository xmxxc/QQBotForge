"""Bundled SQLite records (user_version 1; 2 once password tasks exist); independent of other extensions and account_sharing data."""

import asyncio
import json
import os
import sqlite3
import threading
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

CREDENTIALS = ('login', 'password')
ROTATION_COLLECTION = 'password_rotation'


class AccountLockedError(RuntimeError):
    """An open password task or a stale selection prevents the account update."""


def account_sync_target(account):
    identity = (account['id'], account['name'], account.get('identity_version'))
    return sha256(json.dumps(identity).encode()).hexdigest()


class ExtensionStore:
    """Bot-partitioned records; committed writes and serialized connection shutdown."""

    def __init__(self, path):
        self.path = str(path)
        self._lock = threading.Lock()
        self._connection = None
        self._closed = False

    def _open(self):
        Path(self.path).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass  # Existing database permissions remain the operator's responsibility.
        else:
            os.close(descriptor)
        conn = sqlite3.connect(self.path, check_same_thread=False)
        try:
            version = conn.execute('PRAGMA user_version').fetchone()[0]
            if version > 2:
                raise RuntimeError('扩展数据库版本高于当前程序')
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute(
                'CREATE TABLE IF NOT EXISTS extension_records (bot TEXT, collection TEXT, id TEXT, payload TEXT NOT NULL, PRIMARY KEY(bot, collection, id))'
            )
            if version == 0:
                conn.execute('PRAGMA user_version=1')
            conn.commit()
            return conn
        except Exception:
            conn.close()
            raise

    def _run(self, sql, params, read):
        with self._lock:
            if self._closed:
                raise RuntimeError('扩展存储已关闭')
            if self._connection is None:
                self._connection = self._open()
            with self._connection:
                cursor = self._connection.execute(sql, params)
                return [json.loads(row[0]) for row in cursor.fetchall()] if read else None

    async def _execute(self, sql, params, read=False):
        return await asyncio.to_thread(self._run, sql, params, read)

    def _atomic(self, action):
        with self._lock:
            if self._closed:
                raise RuntimeError('扩展存储已关闭')
            if self._connection is None:
                self._connection = self._open()
            conn = self._connection
            conn.execute('BEGIN IMMEDIATE')
            try:
                result = action(conn)
                conn.commit()
                return result
            except BaseException:
                conn.rollback()
                raise

    async def atomic(self, action):
        """One SQLite transaction; cancellation cannot recall work already running in its thread."""
        return await asyncio.to_thread(self._atomic, action)

    async def ready(self):
        await self._execute('SELECT 1', ())

    async def all(self, bot, collection):
        return await self._execute('SELECT payload FROM extension_records WHERE bot=? AND collection=? ORDER BY rowid', (bot, collection), True)

    async def project(self, bot, collection, fields):
        """Only ``fields`` of each record: SQLite extracts them, other values never reach Python.

        Same rows as ``all`` (no second copy to keep in sync); a missing field reads as None.
        """
        projection = self._projection(fields)
        return await self._execute(f'SELECT {projection} FROM extension_records WHERE bot=? AND collection=? ORDER BY rowid', (bot, collection), True)

    @staticmethod
    def _projection(fields):
        if not fields or not all(isinstance(f, str) and f.isidentifier() for f in fields):
            raise ValueError('投影字段无效')
        columns = ', '.join(f"'{f}', payload -> '$.{f}'" for f in fields)
        return f'json_object({columns})'

    async def get(self, bot, collection, key):
        rows = await self._execute('SELECT payload FROM extension_records WHERE bot=? AND collection=? AND id=?', (bot, collection, key), True)
        return rows[0] if rows else None

    def _account_row(self, conn, bot, account, *, fields=None):
        projection = 'payload' if fields is None else self._projection(fields)
        row = conn.execute(f'SELECT {projection} FROM extension_records WHERE bot=? AND collection=? AND id=?', (bot, 'accounts', account)).fetchone()
        return str(row[0]) if row else None

    async def _rotation_records(self):
        return await self._execute(
            "SELECT json_object('bot',bot,'account',id,'state',json(payload)) FROM extension_records WHERE collection=?",
            (ROTATION_COLLECTION,),
            True,
        )

    @staticmethod
    def _clear_rotation_window(conn, bot, account):
        conn.execute(
            "UPDATE extension_records SET payload=json_remove(payload,'$.pending','$.inflight','$.deferred_cron') "
            'WHERE bot=? AND collection=? AND id=?',
            (bot, ROTATION_COLLECTION, account),
        )

    def _sync_target(self, conn, bot, account):
        groups = []
        for group in sorted(set(account['open_groups'])):
            row = conn.execute(
                'SELECT payload FROM extension_records WHERE bot=? AND collection=? AND id=?',
                (bot, 'groups', group),
            ).fetchone()
            record = json.loads(row[0]) if row else {}
            groups.append((group, record.get('enabled'), record.get('scope_version')))
        version = (
            account_sync_target(account), account['enabled'], account.get('scope_version'),
            account.get('password_version'), groups,
        )
        token = sha256(json.dumps(version).encode()).hexdigest()
        return token, frozenset(group for group, enabled, _ in groups if enabled)

    async def _sync_targets(self, bot):
        """Read one consistent local directory without exposing stored credentials."""
        def read(conn):
            projection = self._projection(('id', 'name', 'enabled', 'open_groups', 'identity_version', 'scope_version', 'password_version'))
            rows = conn.execute(
                f'SELECT {projection} FROM extension_records WHERE bot=? AND collection=? ORDER BY rowid', (bot, 'accounts'),
            )
            return tuple(
                (account['id'], account['name'], account['enabled'], *self._sync_target(conn, bot, account))
                for raw, in rows for account in (json.loads(raw),)
            )

        return await self.atomic(read)

    async def _sync_password(self, bot, key, password, *, expected_target, group=None, allowed=None, guard=None):
        """Compare and update just the saved password and its delivery window."""
        def save(conn):
            row = self._account_row(conn, bot, key)
            if not row:
                raise AccountLockedError('账号资料已变化，请重新选择')
            account = json.loads(row)
            target, groups = self._sync_target(conn, bot, account)
            if target != expected_target or (group and (not account['enabled'] or group not in groups)):
                raise AccountLockedError('账号资料已变化，请重新选择')
            self._guard_account(conn, bot, key)
            if guard is not None:
                guard(conn)
            if allowed is not None and not allowed():
                raise AccountLockedError('资格或会话已变化，请重新选择')
            if account['password'] != password:
                account['password'] = password
                self._clear_rotation_window(conn, bot, key)
            account['password_version'] = uuid4().hex
            conn.execute(
                'UPDATE extension_records SET payload=? WHERE bot=? AND collection=? AND id=?',
                (json.dumps(account, ensure_ascii=False), bot, 'accounts', key),
            )
            return account

        return await self.atomic(save)

    async def put(self, bot, collection, key, record, base=None, *, expected_target=None):
        if collection == 'accounts':
            return await self._put_account(bot, key, record, base=base, expected_target=expected_target, versioned=False)
        await self._execute(
            'INSERT INTO extension_records VALUES (?,?,?,?) ON CONFLICT(bot,collection,id) DO UPDATE SET payload=excluded.payload',
            (bot, collection, key, json.dumps(record, ensure_ascii=False)),
        )

    async def _put_account(self, bot, key, record, base=None, *, expected_target=None, versioned=True):
        """Save an account, checking the caller's original credentials under the write lock."""

        def save(conn):
            row = self._account_row(conn, bot, key)
            old = json.loads(row) if row else {}
            if expected_target is not None and (not row or account_sync_target(old) != expected_target):
                raise AccountLockedError('账号资料已变化，请重新选择')
            if row and base is not None and any(old.get(field) != base.get(field) for field in CREDENTIALS):
                raise AccountLockedError('账号凭据刚刚变化，请刷新后重试')
            # Scope/enablement edits stay possible; credentials belong to the open intent.
            if row and any(old.get(field) != record.get(field) for field in CREDENTIALS):
                self._guard_account(conn, bot, key)
                self._clear_rotation_window(conn, bot, key)
            saved = dict(record)
            if versioned:
                # Renaming invalidates directory selections without changing the login identity.
                if not row or any(old.get(field) != record.get(field) for field in ('enabled', 'open_groups', 'name')):
                    saved['scope_version'] = uuid4().hex
                elif 'scope_version' in old:
                    saved['scope_version'] = old['scope_version']
                if row and old.get('login') != record.get('login'):
                    saved['identity_version'] = uuid4().hex
                elif 'identity_version' in old:
                    saved['identity_version'] = old['identity_version']
            if row and old.get('password') != record.get('password'):
                saved['password_version'] = uuid4().hex
            elif 'password_version' in old:
                saved['password_version'] = old['password_version']
            conn.execute(
                'INSERT INTO extension_records VALUES (?,?,?,?) ON CONFLICT(bot,collection,id) DO UPDATE SET payload=excluded.payload',
                (bot, 'accounts', key, json.dumps(saved, ensure_ascii=False)),
            )

        await self.atomic(save)

    @staticmethod
    def _guard_account(conn, bot, key):
        if (
            conn.execute("SELECT 1 FROM sqlite_master WHERE name='ninja3_password_tasks'").fetchone()
            and conn.execute('SELECT 1 FROM ninja3_password_tasks WHERE bot=? AND account=? AND active=1', (bot, key)).fetchone()
        ):
            raise AccountLockedError('账号改密任务未解决，禁止修改登录凭据或删除')

    async def delete(self, bot, collection, key):
        if collection == 'accounts':

            def remove(conn):
                self._guard_account(conn, bot, key)
                conn.execute('DELETE FROM extension_records WHERE bot=? AND collection IN (?,?) AND id=?', (bot, collection, ROTATION_COLLECTION, key))

            return await self.atomic(remove)
        await self._execute('DELETE FROM extension_records WHERE bot=? AND collection=? AND id=?', (bot, collection, key))

    async def _remove_group(self, bot, group):
        def remove(conn):
            records = conn.execute('SELECT id,payload FROM extension_records WHERE bot=? AND collection=?', (bot, 'accounts')).fetchall()
            for key, payload in records:
                account = json.loads(payload)
                if group in account['open_groups']:
                    account['open_groups'] = [item for item in account['open_groups'] if item != group]
                    account['scope_version'] = uuid4().hex
                    conn.execute('UPDATE extension_records SET payload=? WHERE bot=? AND collection=? AND id=?',
                                 (json.dumps(account, ensure_ascii=False), bot, 'accounts', key))
            conn.execute('DELETE FROM extension_records WHERE bot=? AND collection=? AND id=?', (bot, 'groups', group))

        await self.atomic(remove)

    def close(self):
        with self._lock:
            self._closed = True
            if self._connection is not None:
                self._connection.close()
                self._connection = None
