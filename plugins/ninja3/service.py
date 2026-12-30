"""忍者必须死3: owner-maintained accounts answered publicly in open groups.

The plugin owns accounts, open groups and which groups each account is open in
(``open_groups``: native QQ group IDs, never authorization resource groups).
Eligibility comes from the authorization module (consumer ``ninja3``), which
reads group state. One owner grant is a continuous source over all of this
consumer's resources; the plugin's own open-group rules narrow it per group.
Group replies are public; the plugin never claims a complete roster.
"""

import asyncio
import contextlib
import json
import re
import sqlite3
import time
from collections import Counter
from uuid import uuid4

from aiohttp import web

from core.base.config import cfg
from core.base.logger import PLUGIN, get_logger
from core.display import clean_display_name, display_group, display_member, format_group, format_member
from core.plugin._blacklist import get_blacklist_map

from . import group_admin, owner_commands
from .emergency import (
    ACCOUNT_CHANGED,
    ACCOUNT_REMOVED,
    ACCOUNT_SCOPE_CHANGED,
    INTENT_KEY_UNAVAILABLE,
    NO_GROUP_ENTRY_ACCOUNTS,
    EmergencyAccountsChangedError,
    EmergencyError,
    EmergencyMode,
    EmergencyNoAccountsError,
)
from .password_batches import OUTCOMES, PasswordBatches
from .password_rotation import DELIVERY_LEASE, PasswordRotation
from .password_tasks import IntentKeyUnavailableError, PasswordTasks, TaskError
from .storage import AccountLockedError, ExtensionStore

log = get_logger(PLUGIN, '忍者必须死3')
PREFIX = '/api/ext/ninja3/'
UNAVAILABLE = '忍者必须死3 存储暂不可用，请联系主人检查后台日志'
CONSUMER = 'ninja3'
FUNCTION = 'query'
OWNER = 'plugin:ninja3'
# New groups are closed: the policy group list mirrors the plugin's open groups.
DEFAULT_POLICY = {'kind': 'explicit', 'groups': [], 'private': False}
GRANT = {
    'function_scope': {'kind': 'function', 'id': FUNCTION},
    'resource_scope': {'kind': 'all'},
    'mode': 'continuous',
    'invoke': True,
    'expires_at': None,
}
NOTICE_WINDOW = 600
# Match fixed words before considering an exact account alias.
ALIAS_RESERVED = re.compile(
    r'/?(?:忍3(?:选择|同步密码|同步操作|批量(?:改密|确认|任务|取消)|改密|确认|重试|任务|取消|恢复|核验|放弃'
    r'|(?:退出)?(?:本群)?紧急模式|(?:本群)?紧急状态)?'
    r'|菜单|账号列表|账号|管理员菜单|主人菜单|主人命令|账号详情|改密|修改密码|自动改密|同步密码|改密记录|授权管理|群状态|紧急模式|本群紧急模式|全局紧急模式|单账号改密'
    r'|授权(?:管理员|查密)?|撤销(?:管理员|查密)?|拉黑|解除拉黑|确认在群|为什么)(?:\s|$)'
)
ACCOUNT_FIELDS = {'name', 'login', 'password', 'description', 'url', 'enabled', 'open_groups'}
GROUP_FIELDS = {'group', 'name', 'enabled', 'auto_grant'}
PAUSED = {'recovery_processing', 'persistence_pending', 'recovery_required'}
REASONS = {
    'no_explicit_permission': '未授权',
    'expired': '授权已到期',
    'membership_unverified': '成员在群事实待核验',
    'member_left': '成员已离群',
    'group_facts_unavailable': '群状态未启用',
    'group_facts_recovery_required': '群状态需恢复基线',
    'group_facts_processing': '群状态处理中',
    'scope_disabled': '本群未在授权范围',
    'resource_disabled': '账号未启用',
    'state_changed': '检查期间状态变化',
}
CHANGED = '账号或授权刚刚变化，请重新发送查询'
PASSWORD_UNAVAILABLE = '改密暂不可用。请到后台「忍者必须死3」查看处理方法。'
# Directory rows: SQLite projects these fields, so login/password never reach the plugin.
DIRECTORY = ('id', 'name', 'enabled', 'open_groups')
# Owner page fields holding native QQ IDs; names are looked up for display only.
GROUP_KEYS = {'group', 'groups', 'open_groups', 'policy_before', 'policy_after'}
MEMBER_KEYS = {'member'}
NAMES_BATCH = 200


def native_ids(value, groups, members):
    if isinstance(value, dict):
        for key, item in value.items():
            target = groups if key in GROUP_KEYS else members if key in MEMBER_KEYS else None
            if target is not None:
                target.update(v for v in (item if isinstance(item, list) else [item]) if isinstance(v, str) and v)
            native_ids(item, groups, members)
    elif isinstance(value, list):
        for item in value:
            native_ids(item, groups, members)


async def display_names(bot, value):
    """Display text for the IDs on an owner page; the response data keeps the native IDs."""
    groups, members = set(), set()
    native_ids(value, groups, members)
    groups, members = sorted(groups), sorted(members)
    # Resolve every identity, with a bounded number of concurrent lookups.
    identities = [(display_group, g) for g in groups] + [(display_member, m) for m in members]
    shown = []
    for start in range(0, len(identities), NAMES_BATCH):
        shown.extend(await asyncio.gather(*(resolve(bot, native) for resolve, native in identities[start : start + NAMES_BATCH])))
    split = len(groups)
    return {'groups': dict(zip(groups, shown[:split], strict=True)), 'members': dict(zip(members, shown[split:], strict=True))}


async def member_label(bot, member, name=''):
    # A name carried by the triggering event is newer than the queued data.db write.
    return format_member(member, name) if (name or '').strip() else await display_member(bot, member)


def unknown_code(code):
    return str(code) == '-1' or isinstance(code, int) and 500 <= code <= 599


class BusinessError(ValueError):
    def __init__(self, message, status=422):
        self.status = status
        super().__init__(message)


class AdminPermissionDisabledError(BusinessError):
    """An authenticated group admin attempted a disabled operation."""

    def __init__(self, permission):
        self.permission = permission
        super().__init__(f'本群暂未开启「{group_admin.PERMISSIONS[permission]}」，请联系主人开启。', 403)


def native(value, label):
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise BusinessError(f'{label}须为原生标识')
    return value


def text(value, label, *, required=False):
    if not isinstance(value, str) or len(value) > 4000 or (required and not value.strip()):
        raise BusinessError(f'{label}须为{"非空" if required else ""}文字（最多 4000 字符）')
    return value


class Ninja3:
    def __init__(self, path, *, access_provider=None, sender_provider=None, clock=time.time):
        # These views use owner_commands, which also imports this service.
        from .account_details import AccountDetails
        from .admin_menu import AdminMenu
        from .password_sync import PasswordSync

        self.store = ExtensionStore(path)
        self.lock = asyncio.Lock()
        self.active = True
        self.access_provider = access_provider or self._access_module
        self.sender_provider = sender_provider or self._bot_sender
        self.clock = clock
        self.revisions = {}
        self.writes = {}
        self.notice_locks = {}
        self.group_lifecycle = None
        self.group_departures = {}
        self.member_departures = {}
        self.departed_groups = set()
        self.menus = {}  # Process-local references: reload invalidates every old menu.
        self.confirmations = owner_commands.Confirmations(self)  # Process-local too: reload invalidates pending buttons.
        self.group_confirmations = owner_commands.Confirmations(self, prefix='n3:group')
        self.owner_commands = owner_commands.OwnerCommands(self)
        self.group_admin = group_admin.GroupAdmins(self)
        self.admin_menu = AdminMenu(self)
        self.password_sync = PasswordSync(self)
        self.password_tasks = PasswordTasks(self.store, notify=self.password_receipt, on_change=self._task_changed, clock=clock)
        self.password_batches = PasswordBatches(self.store, self.password_tasks, notify=self.password_batch_receipt, clock=clock)
        self.emergency = EmergencyMode(self.store, self.password_tasks, notify=self.emergency_receipt, clock=clock)
        self.rotation = PasswordRotation(self.store, self.password_tasks, available=self.rotation_available, clock=lambda: self.clock())
        self.account_details = AccountDetails(self)

    @staticmethod
    def _access_module():
        from core.application import get_app

        app = get_app()
        return app.module_manager.get('access_control') if app and app.module_manager else None

    @staticmethod
    def _bot_sender(bot):
        from core.application import get_app

        app = get_app()
        instance = app.get_bot(bot) if app else None
        return instance.sender if instance else None

    async def initialize(self):
        await self.store.ready()
        await self.password_tasks.initialize()
        await self.password_batches.initialize()
        await self.emergency.initialize()
        self.group_admin.attach()

    def close(self):
        self.active = False
        self.password_sync.invalidate()
        self.group_admin.close()
        if self.group_lifecycle is not None:
            self.group_lifecycle.cancel()
        self.rotation.stop.set()
        self.emergency.closed = True
        self.password_tasks.closed = True
        self.password_batches.closed = True
        self.store.close()

    def access(self):
        module = self.access_provider()
        if module is None or not module.active:
            raise BusinessError('黑白名单授权模块未启用，查询暂停，请联系主人', 503)
        return module

    def password_change_ready(self, bot):
        # The loaded key can seal a new intent. Each existing intent has its own recovery checks.
        return self.active and self.plugin_available(bot) and not self.password_tasks.closed and self.password_tasks.cipher.ready

    def rotation_available(self, bot):
        config = cfg.get_bot_config(bot)
        return self.active and config and config.get('enabled', True) and self.plugin_available(bot) and self.emergency.current(bot)

    # ---------- versions ----------

    @contextlib.contextmanager
    def writing(self, bot):
        # Bumped before and after: a read that started earlier, or overlaps the write, is stale.
        self.revisions[bot] = self.revisions.get(bot, 0) + 1
        self.writes[bot] = self.writes.get(bot, 0) + 1
        try:
            yield
        finally:
            self.writes[bot] -= 1
            self.revisions[bot] += 1

    def revision(self, bot):
        return self.revisions.get(bot, 0)

    def unchanged(self, bot, revision):
        return self.active and not self.writes.get(bot) and self.revision(bot) == revision

    def _task_changed(self, bot):
        """Durable task commits invalidate in-flight account queries like owner writes."""
        self.revisions[bot] = self.revisions.get(bot, 0) + 1

    @staticmethod
    async def declare(acl, bot):
        # The declaration interface never overwrites an existing owner policy.
        await acl.declare(bot, CONSUMER, owner=OWNER, functions={FUNCTION: DEFAULT_POLICY})

    async def sync(self, bot, change, apply):
        """Run one owner-configuration sync and record it; member queries never write authorization.

        ``apply(acl)`` changes only what this save needs. It reads the authorization
        snapshot as its last await before its single write, so an owner edit made in
        the authorization page in between is never reverted (no await separates them).
        """
        acl = self.access_provider()
        result = {'id': uuid4().hex, 'kind': 'acl_sync', 'created_at': self.clock(), **change}
        if acl is None or not acl.active:
            result['status'] = 'unavailable'
        else:
            try:
                await self.declare(acl, bot)
                result.update(await apply(acl), status='saved')
            except (RuntimeError, ValueError, sqlite3.Error, OSError) as error:
                result.update(status='failed', error=type(error).__name__)
        await self.store.put(bot, 'operations', result['id'], result)
        log.info(f'[{bot}] 授权同步 {change} status={result["status"]}')
        return result

    async def sync_account(self, bot, key):
        """Only this account's resource entry (ID and enablement, no category groups); others keep their authorization state."""

        async def apply(acl):
            account = await self.store.get(bot, 'accounts', key)
            resources = (await acl.access_snapshot(bot, CONSUMER))['resources']
            before = resources.get(key)
            inventory = {**resources, key: {'id': key, 'groups': [], 'enabled': account['enabled']}} if account else dict(resources)
            if not account:
                inventory.pop(key, None)
            after = inventory.get(key)
            if before != after:
                await acl.declare_resources(bot, CONSUMER, list(inventory.values()))
            return {'resource_before': before and before['enabled'], 'resource_after': after and after['enabled']}

        return await self.sync(bot, {'account': key}, apply)

    async def sync_group(self, bot, group):
        """Only this group in the policy scope and its native-join rule; kind, private switch, other groups, sources and denials are kept."""

        async def apply(acl):
            record = await self.store.get(bot, 'groups', group)
            # Automatic grants on trusted native joins only for an open group the owner opted in.
            wanted = bool(record and record['enabled'] and record.get('auto_grant'))
            rules = (await acl.access_snapshot(bot, CONSUMER)).get('join_rules', [])
            had = any((r['function'], r['group']) == (FUNCTION, group) for r in rules)
            if had and not wanted:
                # Stop automatic grants before anything else changes.
                await acl.manage_access(bot, CONSUMER, 'join_rule', function=FUNCTION, group=group, enabled=False)
            configured = (await acl.access_snapshot(bot, CONSUMER))['functions'][FUNCTION]
            groups = [g for g in configured['groups'] if g != group] + ([group] if record and record['enabled'] else [])
            if groups != configured['groups']:
                await acl.manage_access(bot, CONSUMER, 'policy', function=FUNCTION, policy={**configured, 'groups': groups})
            if wanted and not had:
                await acl.manage_access(bot, CONSUMER, 'join_rule', function=FUNCTION, group=group, enabled=True)
            return {'policy_before': configured['groups'], 'policy_after': groups, 'auto_grant_before': had, 'auto_grant_after': wanted}

        return await self.sync(bot, {'group': group}, apply)

    # ---------- owner management (HTTP) ----------

    @staticmethod
    def public(account):
        return {k: v for k, v in account.items() if k not in {'password', 'identity_version', 'scope_version', 'password_version'}}

    async def sync_local_password(self, bot, key, password, *, expected_target, group=None, allowed=None, guard=None):
        """Caller holds the plugin lock and supplies its final authorization check."""
        text(password, '密码', required=True)
        with self.writing(bot):
            return await self.store._sync_password(
                bot, key, password, expected_target=expected_target, group=group, allowed=allowed, guard=guard,
            )

    async def validate_account(self, bot, data, key='', *, create=False):
        if not isinstance(data, dict) or set(data) - ACCOUNT_FIELDS:
            raise BusinessError('账号字段无效')
        if create and not {'name', 'login', 'password'} <= data.keys():
            raise BusinessError('请填写名称、登录账号和密码')
        for field, label in (('name', '名称'), ('login', '登录账号'), ('password', '密码')):
            if field in data:
                text(data[field], label, required=True)
        for field, label in (('description', '说明'), ('url', '地址')):
            if field in data:
                text(data[field], label)
        if 'enabled' in data and not isinstance(data['enabled'], bool):
            raise BusinessError('启用状态须为布尔值')
        if 'open_groups' in data:
            groups = data['open_groups']
            if not isinstance(groups, list) or len(groups) > 100:
                raise BusinessError('开放群须为最多 100 个群原生 ID')
            known = {g['group'] for g in await self.store.all(bot, 'groups')}
            for group in groups:
                if native(group, '开放群') not in known:
                    raise BusinessError('开放群须先在“群”中添加', 404)
            data['open_groups'] = list(dict.fromkeys(groups))
        if 'name' in data:
            data['name'] = data['name'].strip()
            if any(a['name'] == data['name'] and a['id'] != key for a in await self.store.all(bot, 'accounts')):
                raise BusinessError('同一 Bot 下账号名称不能重复', 409)
            if ALIAS_RESERVED.match(data['name']):
                log.info(f'[{bot}] 账号名称与固定命令重名，请用「账号 名称」查询')
        return data

    async def manage_account(self, bot, operation, data=None, key='', *, include_sync_target=False, expected_target=None):
        if not self.active:
            raise BusinessError('忍者必须死3 未加载', 503)
        async with self.lock:
            if operation == 'list':
                accounts = [self.public(a) for a in await self.store.all(bot, 'accounts')]
                if include_sync_target:
                    targets = {key: version for key, _, _, version, _ in await self.store._sync_targets(bot)}
                    for account in accounts:
                        account['sync_target'] = targets.get(account['id'])
                return accounts
            old = await self.store.get(bot, 'accounts', key) if key else None
            if operation in {'update', 'delete'} and not old:
                raise BusinessError('账号不存在', 404)
            if operation == 'update' and expected_target is not None:
                if not isinstance(data, dict) or data.keys() != {'password'}:
                    raise BusinessError('同步密码只能更新密码')
                updated = await self.sync_local_password(bot, key, data['password'], expected_target=expected_target)
                return {**self.public(updated), 'acl_sync': {'status': 'not_needed'}}
            if operation == 'delete':
                with self.writing(bot):
                    await self.store.delete(bot, 'accounts', key)
                log.info(f'[{bot}] 删除账号 {key}')
                return {'id': key, 'acl_sync': await self.sync_account(bot, key)}
            if operation not in {'create', 'update'}:
                raise BusinessError('未知账号操作')
            data = await self.validate_account(bot, dict(data) if isinstance(data, dict) else data, key, create=operation == 'create')
            # New accounts are closed until explicitly enabled and opened in groups.
            account = old.copy() if old else {'id': uuid4().hex, 'description': '', 'url': '', 'enabled': False, 'open_groups': []}
            was_enabled = old['enabled'] if old else None
            account.update(data)
            with self.writing(bot):
                await self.store._put_account(bot, account['id'], account, base=old)
            log.info(f'[{bot}] 保存账号 {account["id"]} 启用={account["enabled"]} 开放群={len(account["open_groups"])}')
            sync = {'status': 'not_needed'} if was_enabled == account['enabled'] else await self.sync_account(bot, account['id'])
            advisory = {'alias_warning': '账号名称与固定命令重名，请用「账号 名称」查询。'} if ALIAS_RESERVED.match(account['name']) else {}
            return {**self.public(account), 'acl_sync': sync, **advisory}

    async def manage_group(self, bot, operation, data=None, key=''):
        if not self.active:
            raise BusinessError('忍者必须死3 未加载', 503)
        async with self.lock:
            if operation == 'list':
                return [{k: v for k, v in record.items() if k != 'scope_version'} for record in await self.store.all(bot, 'groups')]
            if operation == 'delete':
                if not await self.store.get(bot, 'groups', key):
                    raise BusinessError('群不存在', 404)
                with self.writing(bot):
                    await self.store._remove_group(bot, key)
                log.info(f'[{bot}] 删除群 {key}')
                return {'group': key, 'acl_sync': await self.sync_group(bot, key)}
            if operation != 'save' or not isinstance(data, dict) or set(data) - GROUP_FIELDS:
                raise BusinessError('群字段无效')
            group = native(data.get('group'), '群')
            if 'enabled' in data and not isinstance(data['enabled'], bool):
                raise BusinessError('开放状态须为布尔值')
            if 'auto_grant' in data and not isinstance(data['auto_grant'], bool):
                raise BusinessError('入群自动授权须为布尔值')
            record = await self.store.get(bot, 'groups', group) or {'group': group, 'name': '', 'enabled': False}
            record.setdefault('auto_grant', False)
            record['auto_grant'] = data.get('auto_grant', record['auto_grant'])
            if 'name' in data:
                record['name'] = text(data['name'], '群备注')[:100]
            enabled = data.get('enabled', record['enabled'])
            if enabled != record['enabled'] or 'scope_version' not in record:
                record['scope_version'] = uuid4().hex
            record['enabled'] = enabled
            with self.writing(bot):
                await self.store.put(bot, 'groups', group, record)
            log.info(f'[{bot}] 保存群 {group} 开放={record["enabled"]} 入群自动授权={record["auto_grant"]}')
            return {**{k: v for k, v in record.items() if k != 'scope_version'}, 'acl_sync': await self.sync_group(bot, group)}

    # ---------- replies ----------

    @staticmethod
    def outcome(result):
        """A message ID is required to confirm delivery for replies and pushes."""
        if isinstance(result, tuple) and result and isinstance(result[0], bool):
            data = result[1] if len(result) > 1 else None
            if not result[0]:
                return 'unknown' if isinstance(data, dict) and unknown_code(data.get('code')) else 'failed'
            result = data
        if not isinstance(result, dict):
            return 'unknown'
        code = result.get('code')
        if code not in (None, 0):
            return 'unknown' if unknown_code(code) else 'failed'
        return 'sent' if any(isinstance(result.get(key), str) and result[key].strip() for key in ('id', 'msg_id')) else 'unknown'

    async def reply(self, event, content, *, gate=None, **kwargs):
        """``gate`` is a synchronous freshness check for sensitive content.

        It runs here and again as Sender's ``send_check``, right before each business
        request (after before_send, client and token preparation). Stale content is
        blocked before any transport attempt and replaced by a notice without it; an
        attempted send is never repeated.
        """
        sender = self.sender_provider(event.appid)
        if sender is None:
            return 'unavailable'
        if gate is None:
            return await self._send(sender, event, content, **kwargs)
        pending = {'check': gate, 'blocked': False}
        if self.fresh(pending):
            state = await self._send(sender, event, content, send_check=lambda: self.fresh(pending), **kwargs)
        else:
            state = 'stale'
        if state != 'sent' and pending['blocked']:
            await self.reply(event, CHANGED)
            return 'stale'
        return state

    async def _send(self, sender, event, content, **kwargs):
        try:
            return self.outcome(await sender.reply(event, content, **kwargs))
        except Exception:  # noqa: BLE001 - transport failures leave the result unknown
            return 'unknown'

    @staticmethod
    def fresh(pending):
        try:
            current = bool(pending['check']())
        except Exception:  # noqa: BLE001 - a failing check is stale, never a pass
            current = False
        pending['blocked'] = pending['blocked'] or not current
        return current

    @staticmethod
    def credentials(account):
        first = [f'名称：{account["name"]}']
        if account.get('description', '').strip():
            first.append(f'说明：{account["description"].strip()}')
        if account.get('url', '').strip():
            first.append(f'地址：{account["url"].strip()}')
        return ['\n'.join(first), account['login'], account['password']]

    # ---------- owner grant ----------

    @staticmethod
    def is_owner(event):
        bot = event.appid
        blocked = event.user_id in get_blacklist_map(bot, 'user') or event.group_id in get_blacklist_map(bot, 'group')
        return not blocked and event.raw_user_id in (cfg.get_bot_config(bot) or {}).get('owner_ids', [])

    async def owner_command(self, event, name):
        """``@Bot <命令> @成员`` short commands; see owner_commands."""
        if name in {'授权管理员', '撤销管理员'} or name in {'授权', '撤销'} and event.is_group and not self.is_owner(event):
            await self.group_admin.command(event, name)
        else:
            await self.owner_commands.run(event, name)

    def account_paused(self, bot, account, *, group=None):
        """A password task and either emergency scope can independently pause queries."""
        return not self.emergency.current(bot, group) or self.password_tasks.is_paused(bot, account)

    async def password_receipt(self, bot, task):
        account = task['account']
        row = await self.store.atomic(lambda conn: self.store._account_row(conn, bot, account, fields=('name',)))
        label = format_group(account, json.loads(row)['name']) if row else '已移除的账号'
        return await self.owner_private(bot, f'{label} · {self.password_summary(task)}\n任务编号 {task["id"]}')

    async def password_batch_receipt(self, bot, batch):
        return await self.owner_private(bot, self.batch_summary(batch, detailed=True))

    async def emergency_receipt(self, bot, state):
        if 'group' in state:
            return await self.owner_private(bot, self.group_emergency_summary(state))
        return await self.owner_private(bot, self.emergency_summary(state))

    @staticmethod
    def emergency_item_label(item, phase):
        status = item.get('current_status', item.get('status'))
        verification = item.get('verification_status')
        if item.get('pending_save'):
            return '需要确认（待保存）'
        if verification == 'verified':
            return '已改好（已核验）'
        if verification == 'key_unavailable':
            return '需要确认（恢复改密设置后核验）'
        if verification == 'exhausted':
            return '需要确认（请人工核对）'
        if verification == 'in_progress':
            return '正在改（正在核验）'
        if verification == 'verified_pending_save':
            return '需要确认（已核验，待保存）'
        if status == 'pending' and phase in {'interrupted', 'exited'}:
            return '没有改（还没开始）'
        if status == 'not_submitted':
            if item.get('reason') == ACCOUNT_CHANGED:
                return '没有改（账号已变化，请重新选择并确认）'
            if item.get('reason') == ACCOUNT_REMOVED:
                return '没有改（账号已移除）'
        labels = {
            'pending': '等待处理',
            'running': '正在改',
            'success': '已改好',
            'not_submitted': '没有改（尚未提交）',
            'rejected': '没有改（平台拒绝）',
            'unknown': '需要确认（结果未知）',
            'reported_success': '需要确认（待保存）',
            'verified_success': '需要确认（待保存）',
            'failed': '需要确认（结果未能读取）',
        }
        return labels.get(status, '需要确认')

    @staticmethod
    def emergency_summary(state):
        items = state.get('accounts', [])
        counts = Counter(Ninja3.emergency_item_label(item, state['phase']) for item in items)
        summary = '，'.join(f'{label} {count}' for label, count in counts.items()) or '无账号'
        lines = [
            f'紧急换密码 · {summary}。',
            '请在主人菜单的「改密记录」逐个查看，或到后台「忍者必须死3」查看「紧急改密记录」。',
        ]
        if any(item.get('status') == 'not_submitted' and item.get('reason') == INTENT_KEY_UNAVAILABLE for item in items):
            lines.append('有账号因改密暂不可用而尚未提交。请先按后台帮助恢复改密，再单独为该账号换密码。')
        if any(item.get('pending_save') for item in items):
            lines.append('请在后台对应账号的「查看详情」获取恢复命令。')
        verification = Counter(item['verification_status'] for item in items if 'verification_status' in item)
        if verification['available']:
            lines.append(f'服务端结果未知的账号中，当前可核验 {verification["available"]}，请在后台对应账号的「查看详情」获取核验命令。')
        if verification['key_unavailable']:
            lines.append(f'待原有改密设置恢复后核验 {verification["key_unavailable"]} 个账号。请按后台「查看详情」处理。')
        if any(status not in {'verified', 'verified_pending_save'} for status in verification):
            lines.append('服务端结果仍未知的账号，在结果明确前暂勿重新改密。')
        for key, label in (
            ('in_progress', '核验处理中'),
            ('verified', '已核验成功'),
            ('verified_pending_save', '已核验成功，待本地保存'),
            ('exhausted', '核验次数已用完'),
            ('unavailable', '当前无法核验'),
        ):
            if verification[key]:
                lines.append(f'{label} {verification[key]}' + ('，请人工核对。' if key == 'exhausted' else '。'))
        return '\n'.join(lines)

    async def owner_private(self, bot, content):
        owner = await self.store.get(bot, 'owners', 'observed_c2c')
        sender = self.sender_provider(bot)
        if (
            not owner
            or sender is None
            or owner.get('authenticated_id') not in (cfg.get_bot_config(bot) or {}).get('owner_ids', [])
            or owner['private_id'] in get_blacklist_map(bot, 'user')
        ):
            return 'unavailable'
        return self.outcome(await sender.send_to_user(owner['private_id'], content))

    async def management_reply(self, event, content):
        """Route owner management results privately while emergency mode is active."""
        if event.is_group and self.emergency.active(event.appid):
            return await self.owner_private(event.appid, content)
        return await self.reply(event, content)

    async def emergency_command(self, event, command=None, *, expected=None, expected_accounts=None, allowed=None):
        """Enter, inspect, or leave persistent global emergency mode.

        Enter, exit and interrupted continuation are two-step owner confirmations;
        status is read-only. A non-owner is silent so the command cannot become a
        management oracle.
        """
        if not self.is_owner(event):
            return
        if event.is_channel:
            return
        bot = event.appid
        command = command or (event.content or '').strip().split(maxsplit=1)[0]
        if command == '忍3紧急状态':
            await self._global_emergency_status(event, bot)
        elif command in {'忍3紧急模式', '忍3退出紧急模式'}:
            # The owner menu calls this adapter after consuming its own confirmation.
            if expected is not None and allowed is not None and (command == '忍3退出紧急模式' or expected_accounts is not None):
                try:
                    message = await self._change_global_emergency(command == '忍3退出紧急模式', bot, expected, expected_accounts, allowed)
                except EmergencyError as error:
                    message = str(error)
                await self._global_reply(event, message)
                return
            if event.is_group:
                await self.owner_private(bot, f'请在与机器人的私聊中发送“{command}”，再确认操作。')
                return
            if not event.is_direct:
                return
            await self._global_emergency_action(event, 'exit' if command == '忍3退出紧急模式' else 'enter')

    async def _global_reply(self, event, content, *, gate=None):
        if event.is_group:
            return await self.owner_private(event.appid, content)
        return await self.reply(event, content, gate=gate)

    async def _global_emergency_status(self, event, bot):
        try:
            result = await self.emergency.status(bot)
            status = {'active': '已开启', 'starting': '已开启', 'exited': '已退出'}.get(result['state'], '未开启')
            message = f'紧急模式：{status}。\n{self.emergency_summary(result)}'
        except EmergencyError as error:
            message = str(error)
        await self._global_reply(event, message)

    async def _change_global_emergency(self, exiting, bot, expected, accounts, allowed):
        if exiting:
            await self.emergency.exit(bot, expected=expected, allowed=allowed)
            return '紧急模式已退出；本群紧急模式和未解决的账号暂停仍独立生效。'
        await self.emergency.enter(bot, expected=expected, expected_accounts=accounts, allowed=allowed)
        return '紧急模式已开启，成员查询已暂停。发送“忍3紧急状态”查看处理进度。'

    async def _global_emergency_action(self, event, action):
        """Owner confirmation card adapter for the global text entry points."""
        bot, actor = event.appid, event.raw_user_id

        def authorized(click):
            return (
                self.active
                and self.plugin_available(bot)
                and click.appid == bot
                and click.is_direct
                and not click.is_group
                and not click.is_channel
                and click.raw_user_id == actor
                and self.is_owner(click)
            )

        if not authorized(event):
            return
        try:
            state = await self.emergency.status(bot)
            transition = self.emergency.transition_state(state)
            active = state['state'] in {'starting', 'active'}
            if (action == 'exit' and not active) or (action == 'enter' and active and state['phase'] != 'interrupted'):
                await self._global_emergency_status(event, bot)
                return

            async def snapshot():
                if action == 'enter':
                    return await self.emergency.review_entry(bot)
                current = await self.emergency.status(bot)
                return self.emergency.transition_state(current), None

            initial = await snapshot()
            if initial[0] != transition:
                await self._global_reply(event, '全局紧急模式已变化，请重新操作')
                return
            if action == 'exit':
                label = '退出全局紧急模式'
                prompt = '退出后将解除全局暂停。本群紧急模式和未解决的账号暂停仍独立生效。'
                confirm_label = '确认退出'
            else:
                continued = state['phase'] == 'interrupted'
                label = '继续全局紧急改密' if continued else '开启全局紧急模式'
                accounts = initial[1]
                prompt = '全局查询仍暂停。' if continued else '开启后将暂停全部忍3成员查询。'
                prompt += f'本次涉及 {len(accounts)} 个账号。'
                if not self.password_change_ready(bot):
                    prompt += '\n改密暂不可用。仍会暂停，请查看处理结果。'
                confirm_label = '确认继续' if continued else '确认开启'

            async def run(click, offered):
                try:
                    message = await self._change_global_emergency(action == 'exit', bot, *offered, lambda: authorized(click))
                except EmergencyAccountsChangedError as error:
                    raise owner_commands.TargetStateChangedError from error
                except EmergencyError as error:
                    message = str(error)
                    if action == 'exit':
                        message += '\n' + self.emergency_summary(await self.emergency.status(bot))
                if authorized(click):
                    await self._global_reply(click, message, gate=lambda: authorized(click))

            async def refresh(click, *, delivery_gate=None):
                if not authorized(click):
                    return
                latest = await snapshot()
                if action == 'enter' and latest[0] == transition and latest != initial:
                    await self._global_reply(click, '账号范围已变化，请重新确认。')
                    await self._global_emergency_action(click, action)
                else:
                    await self._global_reply(click, '全局紧急模式已变化，请重新操作')

            async def unchanged():
                return await snapshot() if authorized(event) else None

            await self.confirmations.offer(
                event,
                prompt,
                label=label,
                state=unchanged,
                run=run,
                confirm_label=confirm_label,
                emergency_action=True,
                allowed=authorized,
                on_changed=refresh,
                fallback='请稍后重试',
                expected_snapshot=initial,
            )
        except (EmergencyError, sqlite3.Error, OSError, RuntimeError, ValueError):
            if authorized(event):
                await self._global_reply(event, '全局紧急模式状态暂不可用，请稍后重试')

    async def on_group_lifecycle(self, event):
        """Observe native departures without treating QQ roles as permission."""
        group = event.appid, event.group_openid
        if event.event_type == 'GROUP_DEL_ROBOT':
            self.group_departures[group] = uuid4().hex
            self.departed_groups.add(group)
            self.password_sync.invalidate(bot=event.appid, group=event.group_openid)
        elif event.event_type == 'GROUP_ADD_ROBOT':
            self.departed_groups.discard(group)
        elif event.event_type == 'GROUP_MEMBER_REMOVE':
            self.member_departures[(*group, event.member_openid)] = uuid4().hex
            self.password_sync.invalidate(bot=event.appid, group=event.group_openid, actor=event.member_openid)

    @staticmethod
    def group_emergency_summary(state):
        status = '已开启' if state['state'] in {'active', 'starting'} else '已退出' if state['state'] == 'exited' else '未开启'
        counts = Counter(
            '账号开放或共享范围变化，已跳过' if item.get('reason') == ACCOUNT_SCOPE_CHANGED else Ninja3.emergency_item_label(item, state['phase'])
            for item in state['accounts']
        )
        progress = '，'.join(f'{label} {count}' for label, count in counts.items()) or '无账号'
        if any(item.get('reason') == INTENT_KEY_UNAVAILABLE for item in state['accounts']):
            progress += '。改密设置暂不可用，请联系主人'
        if state['error'] == 'authority_lost':
            progress += '。操作者资格或机器人在群状态已变化，未提交的请求已停止'
        suffix = '。如需继续，请重新发送“忍3本群紧急模式”确认' if state['phase'] == 'interrupted' else ''
        if status == '已开启':
            if len(counts) == 1 and '已改好' in counts and not state['error'] and not suffix:
                progress = f"{counts['已改好']} 个账号已改好"
            return f'本群紧急模式已开启，查密已暂停。\n{progress}{suffix}。'
        return f'本群紧急模式{status}。改密进度：{progress}{suffix}。'

    async def group_emergency_gate(self, event):
        bot, group, actor = event.appid, event.group_id, event.raw_user_id
        if not group_admin.group_message(event):
            return None
        group_key = bot, group
        actor_key = bot, group, actor

        def departure_snapshot():
            return (
                *(self.group_departures.get(key) for key in (group_key, (bot, None))),
                *(self.member_departures.get(key) for key in (actor_key, (bot, group, None), (bot, None, None), (bot, None, actor))),
            )

        initial_departures = departure_snapshot()
        owner = self.is_owner(event)
        try:
            admin_gate = None if owner else await self.group_admin.emergency_gate(bot, group, actor)
        except AdminPermissionDisabledError as error:
            await self.reply(event, str(error))
            return None
        except (BusinessError, sqlite3.Error, OSError, RuntimeError, ValueError):
            return None

        def authorized(click):
            return (
                self.active
                and self.plugin_available(bot)
                and click.appid == bot
                and click.group_id == group
                and click.raw_user_id == actor
                and click.is_group
                and not click.is_channel
                and not group_admin.blocked(bot, group, actor)
                and (self.is_owner(click) if owner else admin_gate())
                and group_key not in self.departed_groups
                and departure_snapshot() == initial_departures
            )

        return authorized if authorized(event) else None

    async def group_emergency_action(self, event, action, *, menu_gate=None, authorized=None, expected=None, after=None):
        """Use the same authorization at the card, confirmation and submission boundaries."""
        bot, group = event.appid, event.group_id
        if action not in {'enter', 'exit', 'status'}:
            return
        if authorized is None:
            authorized = await self.group_emergency_gate(event)
        if authorized is None or not authorized(event):
            return

        revision = self.revision(bot)

        def deliverable(click):
            return authorized(click) and self.unchanged(bot, revision) and (menu_gate is None or menu_gate(click))

        require_accounts = not self.is_owner(event)
        try:
            state = await self.emergency.status(bot, group=group)
            transition = self.emergency.transition_state(state)
            if expected is not None and transition != expected:
                await self.reply(event, '本群紧急模式已变化，请重新操作', gate=lambda: deliverable(event))
                if after is not None and authorized(event):
                    await after(event)
                return
            active = state['state'] in {'starting', 'active'}
            if action == 'status' or (action == 'exit' and not active) or (action == 'enter' and active and state['phase'] != 'interrupted'):
                await self.reply(event, self.group_emergency_summary(state), gate=lambda: deliverable(event))
                return

            async def snapshot():
                if action == 'enter':
                    try:
                        return await self.emergency.review_entry(bot, group=group, require_accounts=require_accounts)
                    except EmergencyNoAccountsError:
                        return None
                current = await self.emergency.status(bot, group=group)
                return self.emergency.transition_state(current), None

            if action == 'enter':
                opened = await self.store.get(bot, 'groups', group)
                if not opened or not opened['enabled']:
                    await self.reply(event, '本群查询已关闭', gate=lambda: deliverable(event))
                    return
            initial = await snapshot()
            if initial is None:
                await self.reply(event, NO_GROUP_ENTRY_ACCOUNTS, gate=lambda: deliverable(event))
                return
            if initial[0] != transition:
                await self.reply(event, '本群紧急模式已变化，请重新操作', gate=lambda: deliverable(event))
                if after is not None and authorized(event):
                    await after(event)
                return
            if action == 'exit':
                label = '退出本群紧急模式'
                prompt = '退出本群紧急模式？'
                if self.emergency.active(bot):
                    prompt += '\n全局紧急模式还开着，退出后本群仍然不能查密。'
                else:
                    prompt += '\n退出后恢复本群查密，单独暂停的账号除外。'
                confirm_label = '确认退出'
            else:
                continued = state['phase'] == 'interrupted'
                label = '继续本群紧急改密' if continued else '开启本群紧急模式'
                accounts = initial[1]
                shared = sum(bool(groups) for _, _, groups in accounts)
                prompt = '继续本群改密？\n本群仍暂停查密。' if continued else '开启本群紧急模式？\n本群会暂停查密。'
                ready = self.password_change_ready(bot)
                prompt += f'将给 {len(accounts)} 个账号改密。' if ready and not continued else f'本次涉及 {len(accounts)} 个账号。'
                if shared:
                    prompt += f'\n其中 {shared} 个账号也在其他群使用，改完后旧密码会失效。'
                if not ready:
                    prompt += '\n现在无法改密，请稍后检查改密记录。'
                confirm_label = '确认继续' if continued else '确认开启'

            async def run(click, offered):
                try:
                    if action == 'exit':
                        await self.emergency.exit(bot, group=group, expected=offered[0], allowed=lambda: authorized(click))
                        remaining = []
                        if self.emergency.active(bot):
                            remaining.append('全局紧急模式')
                        paused = self.password_tasks.paused_accounts(bot)
                        if paused is None or any(
                            a['enabled'] and group in (a['open_groups'] or []) and a['id'] in paused
                            for a in await self.store.project(bot, 'accounts', DIRECTORY)
                        ):
                            remaining.append('账号暂停')
                        message = '本群紧急模式已退出。'
                        if remaining:
                            message += '仍生效：' + '、'.join(remaining) + '。'
                    else:
                        await self.emergency.enter(
                            bot, group=group, expected=offered[0], expected_accounts=offered[1],
                            allowed=lambda: authorized(click), require_accounts=require_accounts,
                        )
                        message = '本群紧急模式已开启，查密已暂停。'
                except EmergencyAccountsChangedError as error:
                    raise owner_commands.TargetStateChangedError from error
                except EmergencyError as error:
                    message = str(error)
                    if action == 'exit':
                        message += '\n' + self.group_emergency_summary(await self.emergency.status(bot, group=group))
                if authorized(click):
                    await self.reply(click, message, gate=lambda: authorized(click))

            async def refresh(click, *, delivery_gate=None):
                if not authorized(click):
                    return

                def gate():
                    return authorized(click) and (delivery_gate is None or delivery_gate())

                latest = await snapshot()
                if latest is None:
                    await self.reply(click, NO_GROUP_ENTRY_ACCOUNTS, gate=gate)
                elif action == 'enter' and latest[0] == transition and latest != initial:
                    await self.reply(click, '账号范围或共享情况已变化，请重新确认。', gate=gate)
                    if gate():
                        await self.group_emergency_action(
                            click,
                            action,
                            menu_gate=menu_gate if delivery_gate is not None else None,
                            authorized=authorized,
                            expected=transition,
                            after=after,
                        )
                else:
                    await self.reply(click, '本群紧急模式已变化，请重新操作', gate=gate)
                    if after is not None and authorized(click):
                        await after(click)

            async def unchanged():
                return await snapshot() if authorized(event) else None

            await self.group_confirmations.offer(
                event,
                prompt,
                label=label,
                state=unchanged,
                run=run,
                confirm_label=confirm_label,
                emergency_action=True,
                allowed=authorized,
                on_changed=refresh,
                fallback='请在本群更新 QQ 后重试',
                expected_snapshot=initial,
                after=after,
                delivery_gate=lambda: deliverable(event),
            )
        except (EmergencyError, sqlite3.Error, OSError, RuntimeError, ValueError):
            if authorized(event):
                await self.reply(event, '本群紧急模式状态暂不可用，请稍后重试', gate=lambda: deliverable(event))

    @staticmethod
    def password_summary(task):
        if task['state'] == 'selected':
            return '等待确认。确认后才会换密码。'
        if task['state'] == 'cancelled':
            return '已取消，未提交改密。'
        if task['local'] == 'committed':
            return '已改好。'
        if task['state'] in {'prepared', 'preparing', 'submitting', 'verifying'} and task['error'] != 'result_not_persisted':
            return '正在改。稍后到后台「忍者必须死3」查看结果。'
        if task['remote'] in {'reported_success', 'verified_success'} or task['error'] == 'result_not_persisted':
            return '需要确认。请在后台「忍者必须死3」查看如何补存结果。'
        if task['remote'] == 'unknown':
            return '需要确认。请到后台「忍者必须死3」查看如何核验，先别再换密码。'
        if task['state'] == 'released':
            return '没有改。已放弃本次改密。'
        return '没有改。请到后台「忍者必须死3」查看下一步。'

    @staticmethod
    def batch_summary(batch, *, detailed):
        """Per-item outcomes; account names only in private chat or the backend."""
        counts = '，'.join(f'{OUTCOMES[k]} {v}' for k, v in batch['counts'].items())
        head = f'忍3批量改密批次 {batch["id"]}（{"指定密码" if batch["mode"] == "specified" else "每账号随机"}）：{batch["state"]}；{counts}。'
        if not detailed:
            return head + '逐项结果请在主人私聊或后台查看。'
        lines = [f'{item["name"]}：{OUTCOMES[item["outcome"]]}' for item in batch['items']]
        return head + '\n' + '\n'.join(lines) + '\n通知结果可在已登录后台查看。'

    async def batch_command(self, event, command, argument, actor):
        bot = event.appid
        # A specified password is accepted only from the owner's real C2C chat (never group,
        # channel or channel DM). Refusals never echo the input.
        private = event.event_type == 'C2C_MESSAGE_CREATE'
        if command == '忍3批量改密':
            names, specified = argument, None
            if '指定' in argument:
                if not private:
                    await self.management_reply(event, '指定密码只接受主人私聊或已登录后台，本条未使用')
                    return
                match = re.fullmatch(r'(.*?)\s*(?<!\S)指定\s+(\S+)\s*', argument)
                if not match:
                    raise TaskError('请按“忍3批量改密 名称… 指定 新密码”发送，“指定”前后留空格')
                names, specified = match.group(1), match.group(2)
            tokens = [t for t in names.replace('，', ' ').replace(',', ' ').replace('、', ' ').split() if t]
            if not tokens:
                raise TaskError('尚未选择账号。发送“忍3批量改密 名称1 名称2”或“忍3批量改密 全部”；默认不选择')
            accounts = await self.store.all(bot, 'accounts')
            if tokens == ['全部']:
                chosen = None
            else:
                by_name = {a['name']: a['id'] for a in accounts}
                if any(t not in by_name for t in tokens):
                    raise TaskError(
                        '有账号名称不存在：' + '、'.join(t for t in tokens if t not in by_name) if private else '有账号名称不存在，请在私聊或后台核对'
                    )
                chosen = [by_name[t] for t in tokens]
            batch = await self.password_batches.select(bot, actor, chosen, new_password=specified)
            confirm = f'发送“忍3批量确认 {batch["id"]}”确认；未确认不会开始。'
            if private:
                scope = '\n'.join(f'{i["name"]}{"（指定密码与旧密码相同，将跳过）" if i["outcome"] == "input_rejected" else ""}' for i in batch['items'])
                await self.management_reply(event, f'已选择 {len(batch["items"])} 个账号：\n{scope}\n{confirm}')
            else:
                await self.management_reply(event, f'已选择 {len(batch["items"])} 个账号，范围请在主人私聊或后台查看。{confirm}')
            return
        if not argument or len(argument) != 32:
            raise TaskError('请提供有效批次编号')
        if command == '忍3批量确认':
            batch = await self.password_batches.confirm(bot, argument, actor)
        elif command == '忍3批量取消':
            batch = await self.password_batches.cancel(bot, argument)
        else:
            batch = await self.password_batches.get(bot, argument)
        # Accepted is not success: the summary reports each account separately.
        await self.management_reply(event, self.batch_summary(batch, detailed=private))

    async def password_command(self, event, content):
        if not self.is_owner(event):
            if self.emergency.active(event.appid):
                return
            await self.reply(event, '仅主人可以操作改密任务')
            return
        if event.is_channel:
            await self.reply(event, '请使用主人群聊或私聊')
            return
        bot = event.appid
        pieces = content.split(maxsplit=1)
        command, argument = pieces[0], pieces[1].strip() if len(pieces) > 1 else ''
        actor = 'qq:' + event.user_id
        try:
            if command.startswith('忍3批量'):
                await self.batch_command(event, command, argument, actor)
                return
            if command == '忍3改密':
                accounts = await self.store.all(bot, 'accounts')
                if not argument:
                    # Group replies are public: account names are listed only in private chat.
                    names = '可选：' + '、'.join(a['name'] for a in accounts) if event.is_direct else '可选名称请在主人私聊或后台查看'
                    await self.management_reply(event, '尚未选择账号。发送“忍3改密 名称”选择一个账号；再普通确认。' + names)
                    return
                account = next((a for a in accounts if a['name'] == argument), None)
                if account is None:
                    raise TaskError('账号不存在，请只提供单个账号名称')
                task = await self.password_tasks.select(bot, account['id'], actor)
                if task['state'] == 'selected':
                    await self.management_reply(event, f'已选择账号。发送“忍3确认 {task["id"]}”确认随机改密；未确认不会开始。')
                    return
            elif not argument or len(argument) != 32:
                raise TaskError('请提供有效改密任务编号')
            elif command == '忍3确认':
                task = await self.password_tasks.confirm(bot, argument, actor)
            elif command == '忍3重试':
                task = await self.password_tasks.retry(bot, argument, actor)
            elif command == '忍3放弃':
                task = await self.password_tasks.release(bot, argument)
            elif command == '忍3取消':
                task = await self.password_tasks.cancel(bot, argument)
            elif command == '忍3恢复':
                task = await self.password_tasks.recover(bot, argument)
            elif command == '忍3核验':
                task = await self.password_tasks.verify(bot, argument)
            else:
                task = await self.password_tasks.get(bot, argument)
            # Group acknowledgement contains no detailed remote result or credentials.
            content = '改密请求已记录，请在主人私聊或后台查看结果。' if event.is_group else f'{self.password_summary(task)}\n任务编号 {task["id"]}'
            await self.management_reply(event, content)
        except TaskError as error:
            await self.management_reply(event, PASSWORD_UNAVAILABLE if isinstance(error, IntentKeyUnavailableError) else str(error))
        except (sqlite3.Error, OSError, RuntimeError) as error:
            log.error(f'[{bot}] 改密任务操作失败: {type(error).__name__}')
            await self.management_reply(event, '改密任务暂不可用，账号保持原有暂停状态，请查看后台')

    # ---------- member queries ----------

    @staticmethod
    def query_allowed(decision):
        return decision['allowed'] and decision['reason'] in {'explicit', 'verified_authority'}

    async def query_decision(self, acl, bot, group, member, resource='', *, action='invoke', authority=None):
        return await acl.evaluate(
            bot, CONSUMER, FUNCTION, group, member, resource, action=action,
            **({'verified_authority': authority} if authority is not None else {}),
        )

    async def queryable_accounts(self, bot, group, member):
        """Account IDs the member can actually query now, mirroring ``query``.

        Function-level invoke eligibility alone is not enough: the group must be
        open, each account must be enabled and open in this group, and a
        per-account ``view`` decision must still pass. Returns the open, enabled,
        unpaused account IDs the member can still read credentials for.
        """
        directory = await self.queryable_directory(bot, group, member)
        return [account['id'] for account in directory[0]] if directory else []

    async def queryable_directory(self, bot, group, member):
        """Return only directory metadata and the ACL decisions to recheck before sending."""
        try:
            acl = self.access()
        except BusinessError:
            return None
        opened = await self.store.get(bot, 'groups', group)
        if not opened or not opened['enabled'] or not self.emergency.current(bot, group):
            return None
        authority = await self.group_admin.query_authority(bot, group, member)
        invoke = await self.query_decision(acl, bot, group, member, authority=authority)
        if not self.query_allowed(invoke):
            return None
        paused = self.password_tasks.paused_accounts(bot)
        if paused is None:
            return None
        accounts = [
            a for a in await self.store.project(bot, 'accounts', DIRECTORY) if a['enabled'] and group in (a['open_groups'] or []) and a['id'] not in paused
        ]
        available, decisions = [], [invoke]
        for account in accounts:
            view = await self.query_decision(acl, bot, group, member, account['id'], action='view', authority=authority)
            if self.query_allowed(view):
                available.append(account)
                decisions.append(view)
        return (available, acl, decisions) if available else None

    async def query(self, event, name=None, *, resource=None, page=0, menu=None, alias=False, guard=None):
        """An alias may only consume the event after one exact, enabled local match."""
        if alias and not name:
            return False
        bot, group, member = event.appid, event.group_id, event.raw_user_id
        if not self.emergency.current(bot, group if event.is_group else None):
            if alias:
                return False
            if self.is_owner(event):
                await self.owner_private(bot, '紧急模式已开启，成员查询暂停')
            return
        if not event.is_group or event.is_channel or not group:
            if alias:
                return False
            await self.reply(event, '请在已开放的群内发送：账号列表')
            return
        revision = self.revision(bot)
        try:
            # Read-only path: no declaration or policy write.
            acl = self.access()
            opened = await self.store.get(bot, 'groups', group)
            if not opened or not opened['enabled']:
                if alias:
                    return False
                await self.reply(event, '本群未开放账号查询')
                return
            directory = [a for a in await self.store.project(bot, 'accounts', DIRECTORY)
                         if a['enabled'] and group in (a['open_groups'] or [])]
            if alias and sum(a['name'] == name for a in directory) != 1:
                return False

            def refusal_gate():
                return (self.unchanged(bot, revision) and self.access_provider() is acl
                        and self.plugin_available(bot) and self.emergency.current(bot, group))

            authority = await self.group_admin.query_authority(bot, group, member)
            invoke = await self.query_decision(acl, bot, group, member, authority=authority)
            if not self.query_allowed(invoke):
                if alias:
                    if invoke['reason'] in {'scope_disabled', 'resource_disabled'} or not refusal_gate():
                        return False
                    await self.refuse(event, invoke, 'query', gate=refusal_gate)
                    return True
                await self.refuse(event, invoke, 'list' if name is None and resource is None else 'query')
                return
            decisions = [invoke]
            # Directory metadata only; credentials are read for one selected, allowed account.
            paused = self.password_tasks.paused_accounts(bot)
            if paused is None:
                if alias:
                    return False
                await self.reply(event, UNAVAILABLE)
                return
            accounts = [a for a in directory if a['id'] not in paused]
            if name is None and resource is None:
                if invoke['reason'] == 'verified_authority':
                    await self.admin_menu.open_query(event, 'list')
                    return
                available = []
                for account in accounts:
                    view = await self.query_decision(acl, bot, group, member, account['id'], action='view', authority=authority)
                    if self.query_allowed(view):
                        available.append(account)
                        decisions.append(view)
                if not self.current(event, revision, acl, decisions, menu, account_ids=[a['id'] for a in accounts]):
                    await self.reply(event, CHANGED)
                    return
                if not available:
                    await self.reply(event, '本群暂无开放账号')
                    return
                last = (len(available) - 1) // 6
                if not 0 <= page <= last:
                    await self.reply(event, '菜单已变化，请重新发送：账号列表')
                    return
                shown = available[page * 6 : (page + 1) * 6]
                items = [(a['name'], {'resource': a['id']}) for a in shown]
                if page:
                    items.append(('上一页', {'page': page - 1}))
                if page < last:
                    items.append(('下一页', {'page': page + 1}))
                title = self.directory_title(page, last)
                await self.offer(event, title, items, lambda: self.current(event, revision, acl, decisions, menu, account_ids=[a['id'] for a in accounts]))
                return
            matches = [a for a in directory if (a['id'] == resource if resource else a['name'] == name)]
            if alias and len(matches) != 1:
                return False
            account = next(iter(matches), None)
            if account is None:
                await self.reply(event, '该账号暂不可查询，请重新发送：账号列表' if resource else f'没找到“{name}”，发“账号列表”看看。')
                return
            if account['id'] in paused:
                if alias:
                    return False
                if self.is_owner(event):
                    task_id = self.password_tasks.active_task_id(bot, account['id'])
                    task_id = (await self.password_batches.batch_for_task(bot, task_id) or task_id) if task_id else '未知'
                    message = f'该账号正在改密（批量任务 {task_id}），暂不可查询'
                else:
                    message = '该账号暂不可查询，请稍后再试'
                await self.reply(event, message)
                return
            view = await self.query_decision(acl, bot, group, member, account['id'], action='view', authority=authority)
            if not self.query_allowed(view):
                if alias:
                    if view['reason'] in {'scope_disabled', 'resource_disabled'} or not refusal_gate():
                        return False
                    await self.refuse(event, view, 'query', gate=refusal_gate)
                    return True
                await self.refuse(event, view, 'query')
                return
            decisions.append(view)
            record = await self.store.get(bot, 'accounts', account['id'])
            # Any write since the directory read bumps the revision; this only rejects a vanished row.
            if record is None:
                if alias:
                    return False
                await self.reply(event, CHANGED)
                return
            contents = self.credentials(record)
        except owner_commands.TargetStateChangedError:
            await self.reply(event, CHANGED)
            return
        except BusinessError as error:
            if alias:
                return False
            await self.reply(event, str(error) if error.status != 503 else '账号查询暂不可用，请联系主人')
            return
        except (RuntimeError, ValueError, sqlite3.Error, OSError) as error:
            if alias:
                return False
            if not self.active:  # unloaded or reloaded mid-query: its store is closed
                await self.reply(event, CHANGED)
                return
            log.error(f'[{bot}] 账号查询暂不可用: {type(error).__name__}')
            await self.reply(event, '账号查询暂不可用，请联系主人')
            return

        # Final gate: after this plugin's last await and again after Sender's preparation.
        def gate():
            return (guard is None or guard()) and self.current(event, revision, acl, decisions, menu, account_snapshot=[record])

        if alias and not self.fresh({'check': gate, 'blocked': False}):
            return False
        for content in contents[:-1]:
            state = await self.reply(event, content, msg_type=0, gate=gate)
            if state != 'sent':
                break
        else:
            state = await self.send_password(event, contents[-1], record, gate)
        log.info(f'[{bot}] 账号{"列表" if name is None and resource is None else "查询"} group={group} member={member} result={state}')
        if alias:
            return True

    async def send_password(self, event, password, record, gate):
        bot, account = event.appid, record['id']
        try:
            token = await self.rotation.prepare_delivery(bot, record)
        except (RuntimeError, sqlite3.Error, OSError) as error:
            if not self.active:
                await self.reply(event, CHANGED)
                return 'stale'
            log.warning(f'[{bot}] 忍3 无法记录密码发送 account={account} error={type(error).__name__}')
            await self.reply(event, '账号查询暂不可用，请稍后再试')
            return 'failed'
        state = 'unknown'
        try:
            async with asyncio.timeout(DELIVERY_LEASE - 30 if token else None):
                state = await self.reply(event, password, msg_type=0, gate=gate, sensitive=True)
        except TimeoutError:
            pass
        finally:
            if token:
                try:
                    await self.rotation.finish_delivery(bot, account, token, sent=state == 'sent')
                except (RuntimeError, sqlite3.Error, OSError) as error:
                    log.warning(f'[{bot}] 忍3 查密后计时保存失败 account={account} error={type(error).__name__}')
        return state

    def current(self, event, revision, acl, decisions, menu=None, *, account_snapshot=None, account_ids=()):
        # Unchanged accounts, open groups and module instances, and current decisions
        # (sources, denial, resource enablement, policy scope, group facts, reloads).
        # #75 account pause and #78 persistent emergency checks must join this gate; it
        # also runs as Sender's send_check, so it must stay synchronous.
        return (
            self.unchanged(event.appid, revision)
            and self.plugin_available(event.appid)
            and self.access_provider() is acl
            and self.emergency.current(event.appid, event.group_id)
            and all(acl.decision_current(event.appid, d) for d in decisions)
            and (menu is None or self.menu_current(event, menu))
            and (not account_ids or self._accounts_current(event.appid, account_ids))
            and (account_snapshot is None or self.password_tasks.query_current(event.appid, account_snapshot))
        )

    def _accounts_current(self, bot, account_ids):
        paused = self.password_tasks.paused_accounts(bot)
        return paused is not None and not (set(account_ids) & paused)

    @staticmethod
    def plugin_available(bot):
        # Interceptors and non-message dispatch do not enforce plugin Bot bindings.
        from core.application import get_app

        app = get_app()
        manager = app.plugin_manager if app else None
        if manager is None:
            return False
        plugin = manager.plugins.get('ninja3')
        bindings = manager.get_plugin_bots().get('ninja3', [])
        return bool(plugin and plugin.enabled and (not bindings or bot in bindings))

    def menu_current(self, event, menu):
        return (
            self.active
            and self.plugin_available(event.appid)
            and event.is_group
            and not event.is_channel
            and (
                (not menu.get('owner_management') or self.is_owner(event))
                and event.raw_user_id == menu['actor']
                if menu.get('actor') else self.emergency.current(event.appid, event.group_id)
            )
            and menu['bot'] == event.appid
            and menu['group'] == event.group_id
            and menu['expires_at'] > self.clock()
        )

    def mention(self, bot):
        name = clean_display_name(getattr(self.sender_provider(bot), '_bot_name', '') or '')
        return '@' + (name if name.replace('_', '').isalnum() else '机器人')

    @staticmethod
    def directory_title(page, last, *, details=False):
        label = '选一个账号查看详情' if details else '账号列表'
        if last:
            label += f'（{page + 1}/{last + 1}）'
        return label if details else label + '\n点账号后，账号和密码会发到群里。'

    async def offer(self, event, title, items, current, *, scoped=False, row_sizes=None, owner_management=False):
        now = self.clock()
        self.menus = {key: value for key, value in self.menus.items() if value['expires_at'] > now}
        token = uuid4().hex
        session = self.menus[token] = {
            'bot': event.appid,
            'group': event.group_id,
            'expires_at': now + 300,
            'actions': [action for _, action in items],
            'actor': event.raw_user_id if scoped or owner_management else None,
            'owner_management': owner_management,
        }

        # Query selections are shared. Scoped management actions carry their own gate.
        def check():
            return self.menu_current(event, session) and current()

        buttons = [{'text': label[:20], 'type': 1, 'data': f'n3:{token}:{i}', 'tips': f'发送：忍3选择 {token} {i}'} for i, (label, _) in enumerate(items, 1)]
        rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
        if row_sizes is not None:
            rows = []
            offset = 0
            for size in row_sizes:
                rows.append(buttons[offset : offset + size])
                offset += size
        if scoped or owner_management:
            for button in buttons:
                button['list'] = [event.raw_user_id]
        markdown = cfg.get_bot_setting(event.appid, 'message.use_markdown', True)
        if markdown:
            state = await self.reply(event, title, buttons=rows, gate=check)
            if state != 'failed':  # sent, stale, unavailable or unknown: never duplicate.
                return
        # Only an explicit rejection falls back; it rechecks before and after Sender's preparation.
        choices = '\n'.join(f'{i}. {label}' for i, (label, _) in enumerate(items, 1))
        hint = '按钮暂不可用，请使用以上文字编号。\n' if markdown else ''
        fallback = f'{title}\n{choices}\n{hint}五分钟内发送“忍3选择 {token} <编号>”'
        await self.reply(event, fallback, msg_type=0, gate=check)

    async def menu(self, event, *, plain_command=False):
        bot, group, actor = event.appid, event.group_id, event.raw_user_id
        revision = self.revision(bot)
        owner = self.is_owner(event)
        try:
            opened = await self.store.get(bot, 'groups', group)
            opened = opened if opened and opened['enabled'] else None
            querying = False
            if opened and self.emergency.current(bot, group):
                try:
                    acl = self.access()
                    snapshot = await acl.access_snapshot(bot, CONSUMER)
                    querying = self.scope_current(event, revision, acl, snapshot)
                except (BusinessError, RuntimeError, ValueError, sqlite3.Error, OSError):
                    if not owner:
                        raise

            items = [('账号列表', {'kind': 'list'})] if querying else []
            title = '忍3 · 主人快捷菜单' if owner else '忍3 · 查密'
            if owner:
                if opened:
                    items.append(('单账号改密', {'manage': '单账号改密', 'scope': opened.get('scope_version')}))
                emergency_allowed = await self.group_emergency_gate(event)
                if emergency_allowed is not None:
                    try:
                        state = await self.emergency.confirmed_status(bot, group=group)
                    except EmergencyError:
                        title += '\n本群紧急模式状态暂不可读，请重试'
                    else:
                        active = state['state'] in {'active', 'starting'}
                        if active or opened:
                            label = '退出本群紧急模式' if active else '开启本群紧急模式'
                            if plain_command:
                                label = '紧急模式'
                            items.append((label, {
                                'manage': '紧急模式', 'allowed': emergency_allowed, 'owner_only': True,
                                'expected': self.emergency.transition_state(state), 'operation': 'exit' if active else 'enter',
                            }))
                if opened:
                    items.append(('账号详情', {'manage': '账号详情', 'scope': opened.get('scope_version')}))
                    items.append(('同步密码', {'manage': '同步密码', 'scope': opened.get('scope_version')}))
                items.append(('主人菜单', {'manage': '主人菜单'}))
            else:
                if not querying:
                    return False
                authority = await self.group_admin.query_authority(bot, group, actor)
                invoke = await self.query_decision(acl, bot, group, actor, authority=authority)
                if not self.query_allowed(invoke):
                    return False
                if invoke['reason'] == 'verified_authority':
                    return await self.admin_menu.open(event)
                title += f'\n也可以直接发「{self.mention(bot)} 账号名」。'

            def current():
                if owner:
                    return (self.unchanged(bot, revision) and self.is_owner(event)
                            and not group_admin.blocked(bot, group, actor) and (bot, group) not in self.departed_groups
                            and (not querying or self.scope_current(event, revision, acl, snapshot)))
                return self.scope_current(event, revision, acl, snapshot) and acl.decision_current(bot, invoke)

            await self.offer(event, title, items, current, owner_management=owner, scoped=owner)
            return True
        except (BusinessError, RuntimeError, ValueError, sqlite3.Error, OSError):
            return False

    async def select(self, event, token, number):
        menu = self.menus.get(token)
        if menu and menu.get('owner_management') and not self.is_owner(event):
            if self.emergency.current(event.appid, event.group_id):
                await self.reply(event, '仅主人可用')
            return
        if not (menu and self.menu_current(event, menu) and 1 <= number <= len(menu['actions'])):
            if event.is_group and self.emergency.active(event.appid):
                if self.is_owner(event):
                    await self.owner_private(event.appid, '菜单已失效，再发一次“账号列表”吧。')
            else:
                await self.reply(event, '菜单已失效，再发一次“账号列表”吧。')
            return
        action = menu['actions'][number - 1]
        if menu.get('actor'):
            if event.event_type == 'INTERACTION_CREATE':
                raw = event.interaction_data or {}
                if (
                    raw.get('type') not in {11, 12}
                    or raw.get('scene') != 'group'
                    or (raw.get('application_id'), raw.get('group_openid'), raw.get('group_member_openid'), raw.get('chat_type'))
                    != (
                        event.appid,
                        event.group_id,
                        event.raw_user_id,
                        1,
                    )
                ):
                    return
            if not menu.get('owner_management'):
                await self.admin_menu.select(event, action, menu)
                return
        if 'manage' in action:
            emergency_allowed = action.get('allowed') if action['manage'] == '紧急模式' else None
            if emergency_allowed is not None and not emergency_allowed(event):
                message = '仅主人可以管理' if action['owner_only'] and not self.is_owner(event) else '菜单已失效，再发一次“菜单”吧。'
                await self.reply(event, message)
                return
            if emergency_allowed is None and not self.is_owner(event):
                await self.reply(event, '仅主人可用' if action['manage'] == '主人菜单' else '仅主人可以管理')
                return
            owner_menu = self.owner_menu()
            if action['manage'] == '主人菜单':
                if owner_menu:
                    await owner_menu.open(event)
                else:
                    await self.reply(event, '主人菜单模块未启用')
                return
            if emergency_allowed is not None:
                await self.group_emergency_action(
                    event, action['operation'], authorized=emergency_allowed, expected=action['expected'],
                    menu_gate=lambda click: self.menu_current(click, menu), after=self.menu,
                )
                return
            revision = self.revision(event.appid)
            opened = await self.store.get(event.appid, 'groups', event.group_id)
            if not opened or not opened['enabled'] or opened.get('scope_version') != action.get('scope'):
                await self.reply(event, '本群开放范围已变化，请重新打开菜单')
            elif self.menu_current(event, menu):
                if action['manage'] == '同步密码':
                    await self.password_sync.open(event, back=self.menu)
                elif action['manage'] == '账号详情':
                    await self.account_details.open(event, back=self.menu)
                elif owner_menu:
                    await owner_menu.ninja_list(event, event.group_id, 'password_accounts', 0, back=('shortcut',))
                else:
                    try:
                        acl = self.access()
                        snapshot = await acl.access_snapshot(event.appid, CONSUMER)
                    except (BusinessError, RuntimeError, ValueError, sqlite3.Error, OSError):
                        await self.reply(event, CHANGED)
                        return

                    def gate():
                        return (
                            self.menus.get(token) is menu
                            and self.menu_current(event, menu)
                            and self.scope_current(event, revision, acl, snapshot, owner_management=True)
                        )

                    await self.reply(event, '主人菜单模块未启用', gate=gate)

        else:
            # Resolve eligibility and credentials anew using the actual sender/clicker.
            await self.query(event, resource=action.get('resource'), page=action.get('page', 0), menu=menu)

    async def scope_open(self, event, *, owner_management=False):
        try:
            revision = self.revision(event.appid)
            opened = await self.store.get(event.appid, 'groups', event.group_id)
            acl = self.access()
            snapshot = await acl.access_snapshot(event.appid, CONSUMER)
            return bool(
                self.plugin_available(event.appid)
                and self.access_provider() is acl
                and acl.active
                and (self.is_owner(event) if owner_management else self.emergency.current(event.appid, event.group_id))
                and (event.appid, CONSUMER) not in acl.scope_pending
                and self.unchanged(event.appid, revision)
                and opened
                and opened['enabled']
                and event.group_id in snapshot['functions'].get(FUNCTION, {}).get('groups', [])
            )
        except (BusinessError, RuntimeError, ValueError, sqlite3.Error, OSError):
            return False

    def scope_current(self, event, revision, acl, snapshot, *, owner_management=False):
        """Synchronous scope freshness check used after the final async read."""
        state = acl.scope_states.get((event.appid, CONSUMER))
        policy = snapshot['functions'].get(FUNCTION)
        return bool(
            self.unchanged(event.appid, revision)
            and self.plugin_available(event.appid)
            and self.access_provider() is acl
            and acl.active
            and (self.is_owner(event) if owner_management else self.emergency.current(event.appid, event.group_id))
            and state is not None
            and acl.generation == snapshot['generation']
            and state['version'] == snapshot['version']
            and (event.appid, CONSUMER) not in acl.scope_pending
            and event.raw_user_id not in get_blacklist_map(event.appid, 'user')
            and event.group_id not in get_blacklist_map(event.appid, 'group')
            and policy is not None
            and event.group_id in policy.get('groups', [])
        )

    @staticmethod
    def owner_menu():
        from core.application import get_app

        app = get_app()
        return app.module_manager.get('owner_menu') if app and app.module_manager else None

    async def route(self, event):
        if not self.plugin_available(event.appid) or not event.is_group or event.is_channel:
            return False
        content = (event.content or '').strip()
        if event.event_type not in {'GROUP_MESSAGE_CREATE', 'GROUP_AT_MESSAGE_CREATE'}:
            return False
        self_mentioned = any(isinstance(mention, dict) and mention.get('bot') is True and mention.get('is_you') is True for mention in event.mentions)
        if (
            self_mentioned
            and not event.is_at_other_bot
            and not event.is_at_all
            and content in {'授权查密', '撤销查密'}
            and not self.is_owner(event)
            and await self.admin_menu.member_command(event, content == '授权查密')
        ):
            return True
        # Exact commands only. Interceptors precede the framework non-@ admission gate.
        if event.event_type == 'GROUP_MESSAGE_CREATE':
            if event.is_at_other_bot or event.is_at_other_user:
                return False
            if not event.is_at_self and not (
                cfg.get_bot_setting(event.appid, 'non_at_message.enabled', False)
                or event.group_id in (cfg.get_bot_setting(event.appid, 'non_at_message.group_whitelist', []) or [])
            ):
                return False
        match = re.fullmatch(r'忍3选择 ([0-9a-f]{32}) ([1-9][0-9]?)', content)
        if match:
            await self.select(event, match[1], int(match[2]))
            return True
        if self_mentioned and len(event.mentions) == 1 and not (event.is_at_other_bot or event.is_at_other_user or event.is_at_all):
            if content in {'', '菜单', '忍3', '管理员菜单'}:
                if self.is_owner(event):
                    owner_menu = self.owner_menu()
                    if content in {'', '菜单'}:
                        return await self.menu(event)
                    if owner_menu:
                        if content == '忍3':
                            await owner_menu.ninja_home(event, event.group_id, back=('shortcut',))
                        else:
                            await owner_menu.ninja_group_settings(event, event.group_id, ('ninja_settings',), {},
                                                                  back=('shortcut',))
                        return True
                elif await self.admin_menu.open(event):
                    return True
                elif content != '管理员菜单':
                    return await self.menu(event) or content == '忍3'
                return content in {'忍3', '管理员菜单'}
            parts = content.split(maxsplit=1)
            command = parts[0] if parts else ''
            if command in {'账号详情', '改密', '单账号改密', '自动改密', '同步密码', '改密记录',
                           '授权管理', '群状态', '紧急模式', '本群紧急模式', '全局紧急模式'}:
                alias = parts[1] if len(parts) == 2 else None
                if self.is_owner(event):
                    if owner_menu := self.owner_menu():
                        try:
                            await owner_menu.ninja_shortcut(event, command, alias)
                        except (owner_commands.TargetStateChangedError, ValueError, RuntimeError, sqlite3.Error, OSError):
                            await self.reply(event, '本群状态已变化或暂不可用，请稍后重试')
                    elif command == '账号详情':
                        await self.account_details.open(event, alias=alias)
                else:
                    handled = await self.admin_menu.shortcut(event, command, alias)
                    if command == '账号详情' and not handled:
                        return False
                return True
        if content in {'', '菜单'} and (event.is_at_other_bot or event.is_at_other_user or event.is_at_all):
            return False
        if content not in {'', '菜单', '账号列表'} or (not content and not self_mentioned):
            return False
        if not await self.scope_open(event, owner_management=content != '账号列表' and self.is_owner(event)):
            return False
        if content == '账号列表':
            await self.query(event)
            return True
        return await self.menu(event, plain_command=content == '菜单' and not self_mentioned)

    async def on_interaction(self, event):
        raw = event.interaction_data or {}
        event.set_callback_code(0)  # Receipt only; business authorization is separate.
        if (event.content or '').startswith('n3:detail:'):
            group = event.group_id
            if (
                raw.get('type') in {11, 12}
                and raw.get('application_id') == event.appid
                and raw.get('scene') == ('group' if group else 'c2c')
                and raw.get('chat_type') == (1 if group else 2)
                and event.raw_user_id == raw.get('group_member_openid' if group else 'user_openid')
                and (not group or group == raw.get('group_openid'))
                and self.account_details.allowed(event)
            ):
                action = re.fullmatch(r'n3:detail:([0-9a-f]{32}):([0-9]{1,2})', event.content)
                confirm = re.fullmatch(r'n3:detail:(ok|no):([0-9a-f]{32})', event.content)
                if action:
                    await self.account_details.click(event, action[1], int(action[2]))
                elif confirm:
                    await self.account_details.confirmations.click(event, confirm[1] == 'ok', confirm[2])
            return
        admin_confirm = re.fullmatch(r'n3:admin:(ok|no):([0-9a-f]{32})', event.content or '')
        if admin_confirm:
            if (
                raw.get('type') in {11, 12}
                and raw.get('scene') == ('group' if event.group_id else 'c2c')
                and raw.get('chat_type') == (1 if event.group_id else 2)
                and raw.get('application_id') == event.appid
                and event.raw_user_id
                and event.raw_user_id == raw.get('group_member_openid' if event.group_id else 'user_openid')
                and (not event.group_id or event.group_id == raw.get('group_openid'))
                and not event.channel_id
                and not event.is_channel
            ):
                await self.group_admin.confirmations.click(event, admin_confirm[1] == 'ok', admin_confirm[2])
            return
        group_scene = event.is_group and event.group_id and raw.get('scene') == 'group' and raw.get('chat_type', 1) == 1
        direct_scene = event.is_direct and not event.group_id and raw.get('scene') == 'c2c' and raw.get('chat_type') == 2
        if not (
            raw.get('type') in {11, 12}
            and (group_scene or direct_scene)
            and event.raw_user_id
            and raw.get('application_id', event.appid) == event.appid
            and not event.channel_id
            and not event.is_channel
            and event.raw_user_id not in get_blacklist_map(event.appid, 'user')
            and event.group_id not in get_blacklist_map(event.appid, 'group')
        ):
            return
        from .password_sync import CALLBACK

        sync = CALLBACK.fullmatch(event.content or '')
        if sync:
            actor_field = 'group_member_openid' if group_scene else 'user_openid'
            if (
                raw.get('application_id') == event.appid and raw.get(actor_field) == event.raw_user_id
                and (not group_scene or (raw.get('chat_type') == 1 and raw.get('group_openid') == event.group_id))
            ):
                await self.password_sync.action(event, *sync.groups())
            return
        confirm = re.fullmatch(r'n3:(ok|no):([0-9a-f]{32})', event.content or '')
        if confirm:
            await self.confirmations.click(event, confirm[1] == 'ok', confirm[2])
            return
        group_confirm = re.fullmatch(r'n3:group:(ok|no):([0-9a-f]{32})', event.content or '')
        if group_confirm:
            if (
                group_scene
                and raw.get('application_id') == event.appid
                and raw.get('group_openid') == event.group_id
                and raw.get('group_member_openid') == event.raw_user_id
            ):
                await self.group_confirmations.click(event, group_confirm[1] == 'ok', group_confirm[2])
            return
        if not group_scene:
            return
        match = re.fullmatch(r'n3:([0-9a-f]{32}):([1-9][0-9]?)', event.content or '')
        if match:
            await self.select(event, match[1], int(match[2]))
        else:
            await self.reply(event, '菜单引用无效，请重新发送：账号列表')

    async def refuse(self, event, decision, action, *, gate=None):
        bot, group, member = event.appid, event.group_id, event.raw_user_id
        reason = decision['reason']
        log.info(f'[{bot}] 查询拒绝 group={group} member={member} reason={reason}')
        # Explicit owner restrictions are not notified: denial, framework blacklist, and
        # a group the owner keeps out of the authorization scope (closed there).
        if decision.get('retryable'):
            await self.reply(event, '暂时无法确认查询资格，请稍后重试', gate=gate)
            return
        if reason in {'denied', 'framework_denied'}:
            await self.reply(event, '你暂无查询权限', gate=gate)
            return
        if reason == 'scope_disabled':
            await self.reply(event, '本群未开放账号查询')
            return
        if reason == 'resource_disabled':
            await self.reply(event, '该账号暂不可查询，请联系主人')
            return
        record = await self.notice(bot, group, member, action, reason, name=event.username)
        # Claim a notice only when this attempt actually reached the owner.
        sent = record['count'] == 1 and record['notification'] == 'sent'
        told = '已通知主人' if sent else '已记录给主人'
        # Unreliable group facts (recovery required, module off) are for the owner to judge.
        unsure = reason in {'group_facts_recovery_required', 'group_facts_unavailable'}
        await self.reply(event, f'暂时无法确认查询资格，{told}' if unsure else f'你暂无查询权限，{told}', gate=gate)

    # ---------- owner notices ----------

    async def notice(self, bot, group, member, action, reason, *, name=''):
        key = json.dumps([group, member], ensure_ascii=False)
        async with self.notice_locks.setdefault((bot, key), asyncio.Lock()):
            now = self.clock()
            record = await self.store.get(bot, 'notices', key)
            if record and now - record['first_at'] < NOTICE_WINDOW:
                # Merged: no new message within ten minutes per Bot, group and member.
                record.update(count=record['count'] + 1, last_at=now, action=action, reason=reason)
                await self.store.put(bot, 'notices', key, record)
                return record
            record = {'id': key, 'group': group, 'member': member, 'action': action, 'reason': reason, 'first_at': now, 'last_at': now, 'count': 1}
            return await self.deliver_notice(bot, record, name=name)

    async def deliver_notice(self, bot, record, *, name=''):
        owner = await self.store.get(bot, 'owners', 'observed_c2c')
        sender = self.sender_provider(bot)
        owner_ids = (cfg.get_bot_config(bot) or {}).get('owner_ids', [])
        if not owner or sender is None or owner.get('authenticated_id') not in owner_ids or owner['private_id'] in get_blacklist_map(bot, 'user'):
            record['notification'] = 'unavailable'
        else:
            what = '查看账号列表' if record['action'] == 'list' else '查询账号'
            group, member = await display_group(bot, record['group']), await member_label(bot, record['member'], name)
            content = (
                f'忍者必须死3：群 {group} 的成员 {member} 尝试{what}，{REASONS.get(record["reason"], record["reason"])}。\n'
                '如需授权，请在该群发送“授权 @该成员”；十分钟内同一成员的后续尝试合并记录，可在后台查看。'
            )
            try:
                record['notification'] = self.outcome(await sender.send_to_user(owner['private_id'], content))
            except Exception:  # noqa: BLE001
                record['notification'] = 'unknown'
        await self.store.put(bot, 'notices', record['id'], record)
        log.info(f'[{bot}] 未授权通知 group={record["group"]} member={record["member"]} notification={record["notification"]}')
        return record

    async def notice_action(self, bot, data):
        if not isinstance(data, dict) or set(data) != {'operation', 'id'} or data['operation'] != 'retry' or not isinstance(data['id'], str):
            raise BusinessError('请提供 retry 和通知 id')
        key = data['id']
        async with self.notice_locks.setdefault((bot, key), asyncio.Lock()):
            record = await self.store.get(bot, 'notices', key)
            if not record:
                raise BusinessError('通知不存在', 404)
            return record if record['notification'] == 'sent' else await self.deliver_notice(bot, record)

    async def owner_status(self, event):
        bot = event.appid
        if not self.is_owner(event):
            return
        if event.is_direct and not event.is_channel:
            await self.store.put(
                bot, 'owners', 'observed_c2c', {'private_id': event.raw_user_id, 'authenticated_id': event.raw_user_id, 'source': 'observed_owner_c2c'}
            )
        accounts = await self.store.all(bot, 'accounts')
        groups = await self.store.all(bot, 'groups')
        pending = [n for n in await self.store.all(bot, 'notices') if n.get('notification') != 'sent']
        lines = [f'忍者必须死3：账号 {len(accounts)} 个（启用 {sum(a["enabled"] for a in accounts)}），开放群 {sum(g["enabled"] for g in groups)} 个']
        if pending:
            lines.append(f'未送达的未授权通知 {len(pending)} 条，请在后台查看')
        if event.is_direct and not event.is_channel:
            lines.append('已记录本私聊为主人通知地址')
        await self.management_reply(event, '\n'.join(lines))

    async def status(self, bot):
        """Read-only comparison of the plugin's open scope with the authorization module's."""
        groups = await self.store.all(bot, 'groups')
        accounts = await self.store.all(bot, 'accounts')
        acl = self.access_provider()
        try:
            snapshot = await acl.access_snapshot(bot, CONSUMER) if acl is not None and acl.active else None
        except (RuntimeError, ValueError, sqlite3.Error, OSError) as error:
            snapshot, reason = None, type(error).__name__
        else:
            reason = '' if snapshot else 'unavailable'
        policy = snapshot['functions'][FUNCTION] if snapshot else None
        resources = snapshot['resources'] if snapshot else {}
        rules = {r['group'] for r in snapshot.get('join_rules', []) if r['function'] == FUNCTION} if snapshot else set()
        rows = [
            {
                'group': g['group'],
                'plugin_open': g['enabled'],
                'acl_open': bool(policy and g['group'] in policy['groups']),
                'plugin_auto_grant': g['enabled'] and g.get('auto_grant', False),
                'acl_auto_grant': g['group'] in rules,
            }
            for g in groups
        ]
        items = [
            {
                'id': a['id'],
                'name': a['name'],
                'plugin_enabled': a['enabled'],
                'acl_resource': 'missing' if a['id'] not in resources else 'enabled' if resources[a['id']]['enabled'] else 'disabled',
            }
            for a in accounts
        ]
        # Both must pass; a mismatch only ever restricts. Saving the group/account again syncs it.
        mismatched = (
            [r['group'] for r in rows if r['plugin_open'] and not r['acl_open']]
            + [r['group'] + '（入群自动授权不一致）' for r in rows if r['plugin_open'] and r['acl_open'] and r['plugin_auto_grant'] != r['acl_auto_grant']]
            + [i['name'] for i in items if i['plugin_enabled'] and i['acl_resource'] != 'enabled']
        )
        return {
            'acl': 'available' if snapshot else reason,
            'policy': policy,
            'groups': rows,
            'accounts': items,
            'restricted_by_acl': mismatched,
            'password_change_ready': self.password_change_ready(bot) if self.plugin_available(bot) else None,
        }

    # ---------- HTTP ----------

    async def http(self, request):
        from web.auth import authorize_request

        denied = authorize_request(request)
        if denied is not None:
            return denied
        bot = request.query.get('bot', '')
        if not cfg.get_bot_config(bot):
            return web.json_response({'success': False, 'error': '请选择有效 Bot'}, status=404)
        parts = request.path[len(PREFIX) :].strip('/').split('/')
        try:
            if parts[0] == 'password-tasks':
                tasks = self.password_tasks
                if request.method == 'GET' and len(parts) <= 2:
                    result = await tasks.list(bot) if len(parts) == 1 else await tasks.get(bot, parts[1])
                elif request.method == 'POST' and len(parts) == 1:
                    body = await request.json()
                    if not isinstance(body, dict) or set(body) != {'account'} or not isinstance(body['account'], str):
                        raise TaskError('请明确选择一个账号，不接收指定密码')
                    result = await tasks.select(bot, body['account'], 'backend')
                elif request.method == 'POST' and len(parts) == 3 and parts[2] in {'confirm', 'retry', 'cancel', 'recover', 'release', 'verify'}:
                    body = await request.json()
                    if body != {}:
                        raise TaskError('任务操作不接收额外参数')
                    if parts[2] in {'confirm', 'retry'}:
                        result = await getattr(tasks, parts[2])(bot, parts[1], 'backend')
                    else:
                        result = await getattr(tasks, parts[2])(bot, parts[1])
                else:
                    raise BusinessError('方法不适用', 405)
                return web.json_response({'success': True, 'data': result})
            if parts[0] == 'emergency':
                if request.method == 'GET' and len(parts) == 1:
                    result = await self.emergency.status(bot)
                elif request.method == 'POST' and len(parts) == 1:
                    if await request.json() != {}:
                        raise TaskError('紧急模式入口不接收额外参数')
                    result = await self.emergency.enter(bot)
                elif request.method == 'POST' and parts[1:] == ['exit']:
                    if await request.json() != {}:
                        raise TaskError('紧急模式入口不接收额外参数')
                    result = await self.emergency.exit(bot)
                else:
                    raise BusinessError('方法不适用', 405)
                return web.json_response({'success': True, 'data': result})
            if parts[0] == 'password-batches':
                batches = self.password_batches
                if request.method == 'GET' and len(parts) <= 2:
                    result = await batches.list(bot) if len(parts) == 1 else await batches.get(bot, parts[1])
                elif request.method == 'POST' and len(parts) == 1:
                    body = await request.json()
                    if not isinstance(body, dict) or not {'accounts'} <= set(body) <= {'accounts', 'password'}:
                        raise TaskError('请提供 accounts（账号列表或 "all"），可选 password')
                    chosen = body['accounts']
                    if chosen != 'all' and not (isinstance(chosen, list) and chosen and all(isinstance(a, str) for a in chosen)):
                        raise TaskError('请明确选择账号或 "all"，默认不选择')
                    if 'password' in body and not isinstance(body['password'], str):
                        raise TaskError('指定密码须为文字')
                    result = await batches.select(bot, 'backend', None if chosen == 'all' else chosen, new_password=body.get('password'))
                elif request.method == 'POST' and len(parts) == 3 and parts[2] in {'confirm', 'cancel'}:
                    if await request.json() != {}:
                        raise TaskError('批次操作不接收额外参数')
                    result = await batches.confirm(bot, parts[1], 'backend') if parts[2] == 'confirm' else await batches.cancel(bot, parts[1])
                else:
                    raise BusinessError('方法不适用', 405)
                return web.json_response({'success': True, 'data': result})
            if parts in (['status'], ['operations']) and request.method == 'GET':
                data = await self.status(bot) if parts == ['status'] else await self.store.all(bot, 'operations')
                return web.json_response({'success': True, 'data': data, 'names': await display_names(bot, data)})
            if parts == ['notices']:
                if request.method == 'GET':
                    data = await self.store.all(bot, 'notices')
                    return web.json_response({'success': True, 'data': data, 'names': await display_names(bot, data)})
                if request.method == 'POST':
                    return web.json_response({'success': True, 'data': await self.notice_action(bot, await request.json())})
                raise BusinessError('方法不适用', 405)
            if len(parts) == 3 and parts[0] == 'accounts' and parts[2] == 'rotation':
                if request.method == 'GET':
                    changes = None
                elif request.method == 'PATCH':
                    changes = await request.json()
                    if not isinstance(changes, dict):
                        raise BusinessError('自动改密设置须为对象')
                else:
                    raise BusinessError('方法不适用', 405)
                prefill = request.headers.get('X-Ninja3-Rotation-Prefill') if changes is not None else None
                result = await self.rotation.settings(bot, parts[1], changes, prefill=prefill)
                if result is None:
                    raise BusinessError('账号不存在', 404)
                return web.json_response({'success': True, 'data': result})
            if parts[0] in {'accounts', 'groups'} and len(parts) <= 2:
                key = parts[1] if len(parts) == 2 else ''
                if parts[0] == 'accounts':
                    operation = {'GET': 'list', 'POST': 'create', 'PATCH': 'update', 'DELETE': 'delete'}.get(request.method)
                    keyed = {'update', 'delete'}
                else:
                    operation = {'GET': 'list', 'POST': 'save', 'DELETE': 'delete'}.get(request.method)
                    keyed = {'delete'}
                if not operation or bool(key) != (operation in keyed):
                    raise BusinessError('方法不适用', 405)
                data = await request.json() if request.method in {'POST', 'PATCH'} else None
                if parts[0] == 'accounts':
                    expected_target = request.headers.get('X-Ninja3-Account-Target') if operation == 'update' else None
                    result = await self.manage_account(bot, operation, data, key, include_sync_target=True, expected_target=expected_target)
                else:
                    result = await self.manage_group(bot, operation, data, key)
                body = {'success': True, 'data': result}
                if operation == 'list':
                    body['names'] = await display_names(bot, result)
                return web.json_response(body, status=201 if operation == 'create' else 200)
            raise BusinessError('入口不存在', 404)
        except (BusinessError, TaskError, EmergencyError, json.JSONDecodeError) as error:
            return web.json_response({'success': False, 'error': str(error)}, status=getattr(error, 'status', 422))
        except AccountLockedError as error:
            return web.json_response({'success': False, 'error': str(error)}, status=409)
        except (sqlite3.Error, OSError, RuntimeError):
            log.error(f'[{bot}] 忍者必须死3 持久化不可用')
            return web.json_response({'success': False, 'error': UNAVAILABLE}, status=503)
