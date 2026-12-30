"""Ninja3 authority bound to one Bot, group and verified membership cycle."""

import sqlite3
from dataclasses import dataclass, field
from uuid import uuid4

from core.base.config import cfg
from core.display import display_group
from core.plugin._blacklist import get_blacklist_map

from . import owner_commands, service
from .storage import account_sync_target

PERMISSIONS = {
    'single': '单账号改密',
    'batch': '批量改密',
    'sync': '同步密码',
    'emergency': '本群紧急模式',
    'member_query': '成员查密授权',
}
DEFAULTS = dict.fromkeys(PERMISSIONS, True) | {'member_query': False}
COLLECTION = 'group_admin'


@dataclass(frozen=True)
class Authority:
    """Server-held stamp. Revalidate with the actual operation context before use."""

    bot: str
    group: str
    actor: str
    permission: str
    generation: str
    grant: str
    switch: str
    facts_generation: str
    facts_version: int
    recovery_revision: int
    departures: tuple


@dataclass(frozen=True)
class AccountTarget:
    id: str
    name: str
    identity: str
    scope_version: str | None
    group_versions: tuple[tuple[str, str | None], ...] = field(repr=False)
    # Keep other group identifiers on the server. Only show the shared count.
    other_groups: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True)
class AccountPlan:
    authority: Authority
    targets: tuple[AccountTarget, ...]
    all_accounts: bool
    single_authority: Authority | None = None

    @property
    def shared_count(self):
        return sum(bool(target.other_groups) for target in self.targets)


def owner_ids(bot):
    return (cfg.get_bot_config(bot) or {}).get('owner_ids', [])


def blocked(bot, group, member):
    return member in get_blacklist_map(bot, 'user') or group in get_blacklist_map(bot, 'group')


def group_message(event):
    return bool(event.is_group and not event.is_channel and event.group_id and event.raw_user_id)


def present(proof):
    row = proof.get('member') or {}
    return proof['usable'] and row.get('status') == 'present' and row.get('bot') is not True and bool(row.get('cycle'))


def active_grant(record, member, proof):
    grant = record['members'].get(member) or {}
    observed = proof.get('member') or {}
    return grant.get('active') is True and bool(observed.get('cycle')) and grant['cycle'] == observed['cycle'] and observed.get('status') != 'left'


def existing_query_grant(decision):
    """Only a current, equivalent grant covers all present and future accounts."""
    if not decision.get('allowed') or decision.get('reason') != 'explicit':
        return None
    return next((
        grant for grant in decision['sources']
        if grant['status'] == 'active' and all(grant.get(key) == value for key, value in service.GRANT.items())
    ), None)


def existing_query_message(grant):
    if grant.get('basis') == 'native_join' and not grant.get('granted_by'):
        return '已有查密授权（入群自动授权），无需重复授权。'
    return '已有查密授权，无需重复授权。'


class GroupAdmins:
    def __init__(self, plugin):
        self.plugin = plugin
        self.generation = uuid4().hex
        self.source = self.subscription = None
        self.authority_records = {}
        self.confirmations = owner_commands.Confirmations(plugin, prefix='n3:admin', menu=True, authorized=self.confirmation_actor)

    def attach(self):
        module = self.plugin.access_provider()
        source = module.group_state() if module and module.active else None
        return self.bind(source)

    def bind(self, source):
        if source is not self.source:
            self.close()
            if source is not None and source.active:
                self.subscription = source.subscribe(self.facts_changed)
                self.source = source
        return self.source

    def close(self):
        if self.subscription is not None:
            self.subscription.cancel()
        self.source = self.subscription = None

    async def record(self, bot, group):
        return await self.plugin.store.get(bot, COLLECTION, group) or {'members': {}, 'switches': {}}

    @staticmethod
    def switches(record):
        return {key: record['switches'].get(key, [default, 'initial']) for key, default in DEFAULTS.items()}

    async def facts_changed(self, change):
        bot, group = change['bot'], change['group']
        plugin = self.plugin
        async with plugin.lock:
            if not plugin.active or self.source is None or change['generation'] != self.source.generation:
                return
            record = await self.record(bot, group)
            in_effect = [member for member, grant in record['members'].items() if grant['active']]
            if not in_effect:
                return
            _, proofs = await self.source.facts(bot, group)
            retired = False
            for member in in_effect:
                proof = proofs.get(member)
                observed = proof['member'] if proof else None
                if observed and (observed['status'] == 'left' or observed.get('cycle') != record['members'][member]['cycle']):
                    record['members'][member].update(active=False, version=uuid4().hex, revoked_at=plugin.clock(), reason='group_lifecycle')
                    self.discard(bot, group, actor=member)
                    retired = True
            if retired:
                await self.save(bot, group, record)

    async def save(self, bot, group, record):
        key = bot, group
        # Gate in-flight emergency submissions while the authorization write settles.
        self.authority_records[key] = None
        with self.plugin.writing(bot):
            await self.plugin.store.put(bot, COLLECTION, group, record)
        self.authority_records[key] = record

    async def verified(self, bot, group):
        source = self.attach()
        if source is None:
            raise service.BusinessError('群状态暂不可用', 503)
        proof, members = await source.facts(bot, group)
        observed = proof.get('group_state') or {}
        if not source.fact_current(proof) or observed.get('status') != 'verified':
            raise service.BusinessError('群状态待核验', 409)
        return source, proof, members

    def owner_allowed(self, event, group):
        return bool(
            self.plugin.active
            and self.plugin.plugin_available(event.appid)
            and group
            and not event.is_channel
            and (not event.group_id or event.group_id == group)
            and self.plugin.is_owner(event)
            and not blocked(event.appid, group, event.raw_user_id)
        )

    async def settings(self, event, group):
        if not self.owner_allowed(event, group):
            raise service.BusinessError('仅主人可用', 403)
        record = await self.record(event.appid, group)
        if not self.owner_allowed(event, group):
            raise owner_commands.TargetStateChangedError
        return self.switches(record), record['members']

    @staticmethod
    def eligible_member(bot, group, member, proof):
        return present(proof) and member not in owner_ids(bot) and not blocked(bot, group, member)

    @staticmethod
    def fact_version(proof):
        return proof['generation'], proof['version'], proof['recovery_revision']

    async def role_list(self, event, group, *, granting):
        """Owner-only member IDs and action versions, plus a final delivery check."""
        bot = event.appid
        if not self.owner_allowed(event, group):
            raise service.BusinessError('仅主人可用', 403)
        revision = self.plugin.revision(bot)
        record = await self.record(bot, group)
        if granting:
            source, fact, members = await self.verified(bot, group)
            ids = [member for member, proof in members.items() if self.eligible_member(bot, group, member, proof) and not active_grant(record, member, proof)]
        else:
            source = fact = None
            ids = [member for member, grant in record['members'].items() if grant['active']]

        def check():
            return (
                self.owner_allowed(event, group)
                and self.plugin.unchanged(bot, revision)
                and (source is None or source is self.source and source.fact_current(fact))
            )

        if not check():
            raise owner_commands.TargetStateChangedError
        entries = [(member, (record['members'].get(member) or {}).get('version'), self.fact_version(fact) if fact else None) for member in sorted(ids)]
        return entries, check

    async def set_switch(self, event, group, permission, enabled, version, generation):
        if permission not in PERMISSIONS or type(enabled) is not bool:
            raise service.BusinessError('管理员权限设置无效')
        bot = event.appid
        async with self.plugin.lock:
            record = await self.record(bot, group)
            value, current = self.switches(record)[permission]
            if not self.owner_allowed(event, group) or self.generation != generation or version != current or enabled == value:
                return False
            record['switches'][permission] = [enabled, uuid4().hex]
            await self.save(bot, group, record)
            if not enabled:
                self.discard(bot, group, permission=permission)
            return True

    def discard(self, bot, group, *, actor=None, permission=None):
        def matches(request):
            if (request['bot'], request['business_group']) != (bot, group):
                return False
            authority = request['snapshot'].get('authority')
            return bool(authority) and (actor is None or authority.actor == actor) and (permission is None or authority.permission == permission)

        self.confirmations.invalidate(matches)
        if permission in (None, 'sync'):
            self.plugin.password_sync.invalidate(bot=bot, group=group, actor=actor, admin_only=True)

    async def identity(self, bot, group, actor):
        """Return the common switches for a current admin, even when all are off."""
        try:
            _, switches, _, _ = await self._authority(bot, group, actor, '')
        except service.BusinessError:
            return None
        return {key: value for key, (value, _) in switches.items()}

    async def member_command_allowed(self, event):
        """Explain explicit grant/revoke attempts without logging passive identity probes."""
        try:
            await self._authority(event.appid, event.group_id, event.raw_user_id, '')
        except service.BusinessError as error:
            if error.status == 403:
                service.log.info('管理员操作拒绝 permission=member_query reason=not_admin')
                message = '只有主人和获得授权的管理员可以操作。'
            else:
                service.log.info('管理员操作拒绝 permission=member_query reason=group_unavailable')
                message = '群状态暂不可用，请稍后重试。'
            if not self.plugin.emergency.active(event.appid):
                await self.plugin.reply(event, message)
            return False
        return True

    def departures(self, bot, group, actor):
        plugin = self.plugin
        return (
            plugin.group_departures.get((bot, group)),
            plugin.group_departures.get((bot, None)),
            *(
                plugin.member_departures.get(key)
                for key in (
                    (bot, group, actor),
                    (bot, group, None),
                    (bot, None, None),
                    (bot, None, actor),
                )
            ),
        )

    async def _authority(self, bot, group, actor, permission):
        plugin = self.plugin
        revision = plugin.revision(bot)
        departures = self.departures(bot, group, actor)
        record = await self.record(bot, group)
        # Missing/revoked grants never need membership details, even during recovery.
        if not permission and not record['members'].get(actor, {}).get('active'):
            raise service.BusinessError('本群管理员身份已失效', 403)
        source, proof, members = await self.verified(bot, group)
        member = members.get(actor)
        if not (
            actor not in owner_ids(bot)
            and not blocked(bot, group, actor)
            and (bot, group) not in plugin.departed_groups
            and member
            and present(member)
            and active_grant(record, actor, member)
        ):
            if permission in PERMISSIONS:
                service.log.info(f'管理员操作拒绝 permission={permission} reason=not_admin')
            raise service.BusinessError('本群管理员身份已失效', 403)
        if not (
            plugin.unchanged(bot, revision)
            and plugin.plugin_available(bot)
            and self.source is source
            and departures == self.departures(bot, group, actor)
        ):
            if permission in PERMISSIONS:
                service.log.info(f'管理员操作拒绝 permission={permission} reason=group_unavailable')
            raise service.BusinessError('群状态暂不可用，请稍后重试。', 409)
        switches = self.switches(record)
        if permission and not switches[permission][0]:
            service.log.info(f'管理员操作拒绝 permission={permission} reason=switch_disabled')
            raise service.AdminPermissionDisabledError(permission)
        stamp = Authority(
            bot,
            group,
            actor,
            permission,
            self.generation,
            record['members'][actor]['version'],
            switches[permission][1] if permission else '',
            proof['generation'],
            proof['version'],
            proof['recovery_revision'],
            departures,
        )
        return stamp, switches, source, member

    async def authorize(self, bot, group, actor, permission):
        """Issue a stamp for a canonical action using authenticated server context."""
        if permission not in PERMISSIONS:
            raise service.BusinessError('管理动作无效')
        stamp, _, _, _ = await self._authority(bot, group, actor, permission)
        return stamp

    async def revalidate(self, stamp, *, bot, group, actor, permission):
        """Return a synchronous final gate after matching the originating stamp."""
        if (stamp.bot, stamp.group, stamp.actor, stamp.permission) != (bot, group, actor, permission) or permission not in {*PERMISSIONS, ''}:
            raise owner_commands.TargetStateChangedError
        plugin = self.plugin
        revision = plugin.revision(bot)
        current, _, source, proof = await self._authority(bot, group, actor, permission)
        if current != stamp or not plugin.unchanged(bot, revision):
            raise owner_commands.TargetStateChangedError

        return self._authority_gate(stamp, source, proof, revision)

    async def query_authority(self, bot, group, actor):
        """Identity alone is sufficient for query, independent of management switches."""
        revision = self.plugin.revision(bot)
        try:
            stamp, _, source, proof = await self._authority(bot, group, actor, '')
        except service.BusinessError:
            return None
        return self._authority_gate(stamp, source, proof, revision)

    def _authority_gate(self, stamp, source, proof, revision):
        plugin = self.plugin
        bot, group, actor = stamp.bot, stamp.group, stamp.actor

        def current_gate(*, during_write=False):
            module = plugin.access_provider()
            # The sync transaction owns the one write that advances this revision.
            fresh = (
                plugin.active and plugin.revision(bot) == revision + 1 and plugin.writes.get(bot) == 1
                if during_write else plugin.unchanged(bot, revision)
            )
            return (
                fresh
                and plugin.plugin_available(bot)
                and module is not None
                and module.active
                and module.group_state() is source
                and source.fact_current(proof)
                and not blocked(bot, group, actor)
                and actor not in owner_ids(bot)
                and (bot, group) not in plugin.departed_groups
                and stamp.departures == self.departures(bot, group, actor)
            )

        return current_gate

    async def emergency_gate(self, bot, group, actor):
        """Bind a long-running operation to its grant, switch and member facts."""
        stamp, _, source, proof = await self._authority(bot, group, actor, 'emergency')
        key = bot, group

        def current():
            module = self.plugin.access_provider()
            if not (
                self.plugin.active
                and self.plugin.plugin_available(bot)
                and module is not None
                and module.active
                and module.group_state() is source
                and self.source is source
                and source.fact_current(proof)
                and actor not in owner_ids(bot)
                and not blocked(bot, group, actor)
            ):
                return False
            if key not in self.authority_records:
                return True
            record = self.authority_records[key]
            if record is None:
                return False
            grant = record['members'].get(actor) or {}
            return grant.get('active') is True and grant.get('version') == stamp.grant and self.switches(record)['emergency'] == [True, stamp.switch]

        return current

    async def _targets(self, bot, group, ids=None):
        records = await self.plugin.store.project(bot, 'groups', ('group', 'enabled', 'scope_version'))
        groups = {row['group']: row for row in records}
        opened = {native for native, row in groups.items() if row['enabled']}
        if group not in opened:
            raise service.BusinessError('本群未开放忍3账号', 403)
        fields = ('id', 'name', 'enabled', 'open_groups', 'identity_version', 'scope_version')
        targets = {}
        for account in await self.plugin.store.project(bot, 'accounts', fields):
            native_groups = set(account['open_groups'])
            if not account['enabled'] or group not in native_groups:
                continue
            targets[account['id']] = AccountTarget(
                account['id'],
                account['name'],
                account_sync_target(account),
                account['scope_version'],
                tuple((native, groups.get(native, {}).get('scope_version')) for native in sorted(native_groups)),
                tuple(sorted((opened & native_groups) - {group})),
            )
        if ids is None:
            return tuple(targets.values())
        if not ids or len(set(ids)) != len(ids) or any(key not in targets for key in ids):
            raise service.BusinessError('所选账号已不在本群开放范围', 409)
        return tuple(targets[key] for key in ids)

    async def directory(self, stamp):
        if stamp.permission not in {'single', 'batch', 'sync', 'emergency'}:
            raise service.BusinessError('管理动作无效')
        gate = await self.revalidate(stamp, bot=stamp.bot, group=stamp.group, actor=stamp.actor, permission=stamp.permission)
        targets = await self._targets(stamp.bot, stamp.group)
        if not gate():
            raise owner_commands.TargetStateChangedError
        return targets

    async def plan(self, bot, group, actor, permission, *, ids=None):
        """Resolve exact targets and capture both switches for a one-account batch."""
        if (
            permission not in {'single', 'batch', 'sync', 'emergency'}
            or (permission in {'single', 'sync'} and (ids is None or len(ids) != 1))
            or (permission == 'emergency' and ids is not None)
        ):
            raise service.BusinessError('管理动作或账号数量无效')
        revision = self.plugin.revision(bot)
        stamp = await self.authorize(bot, group, actor, permission)
        targets = await self._targets(bot, group, ids)
        if not targets and permission != 'emergency':
            raise service.BusinessError('本群暂无开放账号', 409)
        single = await self.authorize(bot, group, actor, 'single') if permission == 'batch' and len(targets) == 1 else None
        gate = await self.revalidate(stamp, bot=bot, group=group, actor=actor, permission=permission)
        if not self.plugin.unchanged(bot, revision) or not gate():
            raise owner_commands.TargetStateChangedError
        return AccountPlan(stamp, targets, ids is None, single)

    async def revalidate_plan(self, plan, *, bot, group, actor, permission, item=None):
        """Confirm all targets, or recheck one fixed item before its submission."""
        primary = await self.revalidate(plan.authority, bot=bot, group=group, actor=actor, permission=permission)
        single = None
        if permission == 'batch' and len(plan.targets) == 1:
            if plan.single_authority is None:
                raise owner_commands.TargetStateChangedError
            single = await self.revalidate(plan.single_authority, bot=bot, group=group, actor=actor, permission='single')

        def gate(*, during_write=False):
            return primary(during_write=during_write) and (single is None or single())

        expected = plan.targets
        if item is not None:
            expected = tuple(target for target in expected if target.id == item)
            if not expected:
                raise owner_commands.TargetStateChangedError
        targets = await self._targets(bot, group, None if item is None and plan.all_accounts else tuple(t.id for t in expected))
        if targets != expected or not gate():
            raise owner_commands.TargetStateChangedError
        return gate

    def confirmation_actor(self, event, request):
        if request['snapshot'].get('authority'):
            return group_message(event) and not blocked(event.appid, event.group_id, event.raw_user_id)
        return self.owner_allowed(event, request['business_group'])

    async def role_state(self, event, group, member, granting, expected, candidate_fact=None):
        bot = event.appid
        if not self.owner_allowed(event, group):
            raise owner_commands.TargetStateChangedError
        record = await self.record(bot, group)
        grant = record['members'].get(member) or {}
        if not self.owner_allowed(event, group) or grant.get('version') != expected:
            raise owner_commands.TargetStateChangedError
        if not granting:
            return {'version': expected} if grant.get('active') else None
        source, proof, members = await self.verified(bot, group)
        target = members.get(member)
        if not source.fact_current(proof) or not self.owner_allowed(event, group) or candidate_fact is not None and self.fact_version(proof) != candidate_fact:
            raise owner_commands.TargetStateChangedError
        if not target or not self.eligible_member(bot, group, member, target):
            raise service.BusinessError('须选择当前已核验在群的成员', 409)
        if active_grant(record, member, target):
            return None
        return {'version': expected, 'fact': proof, 'cycle': target['member']['cycle']}

    async def offer_role(self, event, group, member, granting, *, version, generation, candidate_fact=None):
        bot = event.appid
        if self.generation != generation:
            raise owner_commands.TargetStateChangedError
        label = '授权管理员' if granting else '撤销管理员'
        initial = await self.role_state(event, group, member, granting, version, candidate_fact)
        if initial is None:
            await self.plugin.reply(event, '该成员已是本群管理员' if granting else '该成员没有本群管理员权限')
            return
        who, where = await service.member_label(bot, member), await display_group(bot, group)

        async def state():
            current = await self.role_state(event, group, member, granting, version, candidate_fact)
            if current != initial:
                raise owner_commands.TargetStateChangedError
            return current

        async def run(click, offered):
            async with self.plugin.lock:
                record = await self.record(bot, group)
                if await state() != offered or not self.owner_allowed(click, group):
                    raise owner_commands.TargetStateChangedError
                if granting:
                    record['members'][member] = {
                        'active': True,
                        'version': uuid4().hex,
                        'cycle': offered['cycle'],
                        'actor': click.raw_user_id,
                        'created_at': self.plugin.clock(),
                    }
                else:
                    record['members'][member].update(
                        active=False, version=uuid4().hex, revoked_at=self.plugin.clock(), revoked_by=click.raw_user_id, reason='owner_revoked'
                    )
                await self.save(bot, group, record)
                if not granting:
                    self.discard(bot, group, actor=member)
            scope = '本群' if click.group_id == group else where
            message = f'已将{who}设为{scope}管理员。' if granting else f'已撤销{who}在{scope}的管理员权限。'
            await self.plugin.reply(click, message)

        await self.confirmations.offer(
            event, f'确认{label}：{where} · {who}？', label=label, state=state, run=run, business_group=group, fallback='请重新打开主人菜单或发送命令'
        )

    async def require_query_scope(self, bot, group):
        if not await self._targets(bot, group):
            raise service.BusinessError('本群暂无开放账号', 409)

    async def query_state(self, event, member, granting):
        plugin = self.plugin
        bot, group, actor = event.appid, event.group_id, event.raw_user_id
        if not plugin.emergency.current(bot, group):
            raise service.BusinessError('成员查密授权已暂停', 403)
        if not group_message(event) or member in {actor, *owner_ids(bot)}:
            raise owner_commands.TargetStateChangedError
        revision = plugin.revision(bot)
        stamp, _, _, actor_fact = await self._authority(bot, group, actor, 'member_query')
        await self.require_query_scope(bot, group)
        record = await self.record(bot, group)
        acl = plugin.access()
        source, _, members = await self.verified(bot, group)
        target = members.get(member)
        row = (target or {}).get('member') or {}
        if row.get('status') == 'left':
            raise service.BusinessError('该成员已退群。', 403)
        if row.get('bot') is True or target and active_grant(record, member, target):
            raise service.BusinessError('只能给本群其他普通成员授权或撤销授权。', 403)
        current_join = source.pending_join_current if granting else source.join_current
        if not target or not (present(target) or current_join(target)):
            raise service.BusinessError('暂时无法确认该成员在群，请主人先确认在群。', 403)
        decision = await acl.evaluate(bot, service.CONSUMER, service.FUNCTION, group, member, action='invoke')
        if granting:
            if decision['reason'] in {'denied', 'framework_denied'}:
                raise service.BusinessError('该成员存在拒绝规则', 403)
            if decision['reason'] == 'scope_disabled':
                raise service.BusinessError('本群未开放忍3查询', 403)
            if decision['reason'] in {'state_changed', 'group_facts_processing', 'group_facts_recovery_required', 'group_facts_unavailable'}:
                raise owner_commands.TargetStateChangedError
            if not present(target) and decision.get('fact_kind') != 'native_join':
                raise service.BusinessError('当前查密规则不支持入群后直接授权，请联系主人。', 403)
        if not plugin.unchanged(bot, revision) or not source.fact_current(actor_fact):
            raise owner_commands.TargetStateChangedError
        state = {
            'authority': stamp,
            'actor_fact': actor_fact,
            'fact': target,
            'acl_version': (decision['generation'], decision['version']),
            'target_version': (record['members'].get(member) or {}).get('version'),
        }
        existing = existing_query_grant(decision) if granting else None
        if existing:
            state['existing'] = (existing, decision, acl)
        return state

    async def offer_query(self, event, member, granting, *, after=None):
        plugin = self.plugin
        bot, group, actor = event.appid, event.group_id, event.raw_user_id
        initial = await self.query_state(event, member, granting)
        if 'existing' in initial:
            grant, decision, acl = initial['existing']
            gate = await self.revalidate(initial['authority'], bot=bot, group=group, actor=actor, permission='member_query')

            def current():
                return (
                    gate() and plugin.access_provider() is acl and acl.decision_current(bot, decision)
                    and member not in owner_ids(bot) and plugin.emergency.current(bot, group)
                )

            await plugin.reply(event, existing_query_message(grant), gate=current)
            return
        where, who = await display_group(bot, group), await service.member_label(bot, member)
        label = '授权查密' if granting else '撤销查密'
        effect = '涵盖当前及以后对本群开放的忍3账号，查询成功后的账密在群内公开可见。' if granting else '撤销该成员的本群忍3查询来源。'

        async def state():
            try:
                current = await self.query_state(event, member, granting)
            except service.BusinessError as error:
                raise owner_commands.TargetStateChangedError from error
            if current != initial:
                raise owner_commands.TargetStateChangedError
            return current

        async def run(click, offered):
            async with plugin.lock:
                if await state() != offered:
                    raise owner_commands.TargetStateChangedError
                gate = await self.revalidate(offered['authority'], bot=bot, group=group, actor=actor, permission='member_query')
                acl = plugin.access()

                async with acl.member_access_write(
                    bot,
                    service.CONSUMER,
                    'grant' if granting else 'revoke',
                    function=service.FUNCTION,
                    group=group,
                    member=member,
                    actor=click.raw_user_id,
                    version=offered['acl_version'],
                    actor_fact=offered['actor_fact'],
                    target_fact=offered['fact'],
                ) as commit:
                    try:
                        await self.require_query_scope(bot, group)
                    except service.BusinessError as error:
                        raise owner_commands.TargetStateChangedError from error
                    if not (gate() and plugin.access_provider() is acl and member not in owner_ids(bot) and plugin.emergency.current(bot, group)):
                        raise owner_commands.TargetStateChangedError
                    result = await commit()
                    if result is None:
                        raise owner_commands.TargetStateChangedError
                if not granting:
                    remaining = await acl.evaluate(bot, service.CONSUMER, service.FUNCTION, group, member, action='invoke')
                    queryable = await self.plugin.queryable_accounts(bot, group, member)
            service.log.info(f'[{bot}] {label} group={group} actor={actor} member={member} result={result.get("id") or result.get("revoked") or "unchanged"}')
            if granting:
                status = '已有查密授权' if result.get('existing') else '已授权查密'
            else:
                status = '已撤销本群查密来源' if result['revoked'] else '没有可撤销的本群查密来源'
                if remaining['allowed']:
                    status += '，其他规则仍允许查询' if queryable else '，其他规则仍保留调用资格，但本群当前无可查账号'
            await plugin.reply(click, f'{status}：{where} · {who}')

        await self.confirmations.offer(
            event,
            f'确认{label}：{where} · {who}？\n{effect}',
            label=label,
            state=state,
            run=run,
            business_group=group,
            fallback='请重新发送命令',
            initiator='发起人',
            after=after,
        )

    async def command(self, event, name):
        plugin = self.plugin
        role = name in {'授权管理员', '撤销管理员'}
        if not group_message(event):
            await plugin.reply(event, '请在目标群内 @机器人 和一位成员')
            return
        if role and not plugin.is_owner(event):
            await plugin.reply(event, '仅主人可用')
            return
        if not role and not await self.member_command_allowed(event):
            return
        target = owner_commands.mention_target(event)
        bot_mentioned = any(isinstance(item, dict) and item.get('is_you') is True and item.get('bot') is True for item in event.mentions)
        if (event.content or '').strip().removeprefix('/') != name or not target or not bot_mentioned or event.is_at_all:
            await plugin.reply(event, f'请发送“{name}”并 @ 一位成员')
            return
        try:
            if role:
                _, members = await self.settings(event, event.group_id)
                await self.offer_role(
                    event, event.group_id, target, name == '授权管理员', version=(members.get(target) or {}).get('version'), generation=self.generation
                )
            else:
                await self.offer_query(event, target, name == '授权')
        except owner_commands.TargetStateChangedError:
            await plugin.reply(event, '身份或权限已变化，请重新发起')
        except service.BusinessError as error:
            await plugin.reply(event, str(error))
        except (RuntimeError, ValueError, sqlite3.Error, OSError) as error:
            service.log.error(f'[{event.appid}] {name}未完成: {type(error).__name__}')
            await plugin.reply(event, '群状态或授权暂不可用，请稍后重试')
