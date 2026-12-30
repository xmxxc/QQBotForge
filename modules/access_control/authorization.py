"""Consumer-owned policy rows and current group facts, independent of account data."""

import asyncio
import copy
import json
import sqlite3
from contextlib import asynccontextmanager
from uuid import uuid4

from core.base.config import cfg
from core.plugin._blacklist import get_blacklist_map

from .audience import Audience
from .bindings import Bindings
from .policy import AccessControl, expiry, identifier

COLLECTION = 'access_consumers'
LEGACY_CYCLE = 'legacy:'
_MISSING = object()


def identifiers(values, *, maximum=500):
    if not isinstance(values, list) or len(values) > maximum:
        raise ValueError('标识须为有界列表')
    return list(dict.fromkeys(identifier(value) for value in values))


def policy(value):
    if not isinstance(value, dict) or set(value) - {'kind', 'groups', 'private', 'members', 'roles'}:
        raise ValueError('策略字段无效')
    kind = value.get('kind')
    if kind not in {'public', 'group', 'members', 'role', 'explicit', 'owner'}:
        raise ValueError('策略须为 public/group/members/role/explicit/owner')
    if type(value.get('private', False)) is not bool:
        raise ValueError('private 须为布尔值')
    result = {'kind': kind, 'groups': identifiers(value.get('groups', [])), 'private': value.get('private', False)}
    if kind == 'members':
        result['members'] = identifiers(value.get('members', []))
    elif 'members' in value:
        raise ValueError('只有 members 策略可指定成员')
    if kind == 'role':
        roles = identifiers(value.get('roles', []), maximum=3)
        if not roles or set(roles) - {'owner', 'admin', 'member'}:
            raise ValueError('角色须明确选择 owner/admin/member')
        result['roles'] = roles
    elif 'roles' in value:
        raise ValueError('只有 role 策略可指定角色')
    return result


class Authorization(AccessControl):
    """Legacy APIs remain readable during migration; scoped API owns new policies.

    Each scoped consumer is a distinct SQLite row. Failure of that row does not
    corrupt another consumer; database-wide failures pause every scoped decision.
    """

    def __init__(self, path, **kwargs):
        super().__init__(path, **kwargs)
        self.generation = uuid4().hex
        self.scope_states = {}
        self.scope_locks = {}
        self.scope_failed = set()
        self.scope_pending = set()
        self.pending_functions = {}
        self.shared_failure = False
        self.fact_subscription = None
        self.fact_source = None
        self.bindings = Bindings(self)
        self.audience = Audience(self)

    @staticmethod
    def group_state():
        from core.application import get_app

        app = get_app()
        source = app.module_manager.get('group_state') if app and app.module_manager else None
        return source if source and source.active else None

    async def initialize(self):
        await super().initialize()
        source = self.group_state()
        if source is not None:
            self._attach(source)

    async def group_state_available(self, source):
        if self.active:
            self._attach(source)

    def _attach(self, source):
        if self.fact_source is not source:
            if self.fact_subscription:
                self.fact_subscription.cancel()
            self.fact_subscription = source.subscribe(self._facts_changed)
            self.fact_source = source

    def _facts(self):
        source = self.group_state()
        if source is None:
            raise RuntimeError('群状态模块未启用')
        self._attach(source)
        return source

    def close(self):
        if self.fact_subscription:
            self.fact_subscription.cancel()
        super().close()

    def _scope_ready(self, key):
        return self.active and not self.shared_failure and key not in self.scope_failed

    async def _read_row(self, bot, consumer):
        try:
            row = await self.store.get(bot, COLLECTION, consumer, missing=_MISSING)
        except (json.JSONDecodeError, TypeError):
            self.scope_failed.add((bot, consumer))
            raise RuntimeError('该消费方记录无法解码') from None
        except (sqlite3.Error, OSError, RuntimeError):
            self.shared_failure = True
            raise
        if row is None:
            self.scope_failed.add((bot, consumer))
            raise RuntimeError('该消费方记录为无效空值')
        return None if row is _MISSING else row

    def _validate_scope(self, state, consumer):
        if not isinstance(state, dict) or state.get('schema_version') != 1 or state.get('id') != consumer or type(state.get('version')) is not int:
            raise ValueError('消费方数据版本或身份无效')
        identifier(state.get('owner'))
        if not isinstance(state.get('functions'), dict) or not isinstance(state.get('resources'), dict):
            raise ValueError('功能与资源结构无效')
        if len(state['functions']) > 100 or len(state['resources']) > 5000:
            raise ValueError('每消费方最多100功能及5000资源')
        for function, configured in state['functions'].items():
            identifier(function)
            normalized = policy(configured)
            if set(normalized) - configured.keys():
                raise ValueError('已保存策略缺少范围字段')
        for resource, metadata in state['resources'].items():
            identifier(resource)
            if not isinstance(metadata, dict) or metadata.get('id') != resource or type(metadata.get('enabled')) is not bool:
                raise ValueError('资源结构无效')
            identifiers(metadata.get('groups'))
        versions = state.get('function_versions', {})
        if (
            not isinstance(versions, dict)
            or any(name not in state['functions'] or type(value) is not int or value < 0 for name, value in versions.items())
            or type(state.get('shared_version', 0)) is not int
        ):
            raise ValueError('资格版本结构无效')
        groups = state.get('function_groups', {})
        if not isinstance(groups, dict):
            raise ValueError('功能组结构无效')
        for key, group in groups.items():
            identifier(key)
            if (
                not isinstance(group, dict)
                or group.get('id') != key
                or any(name not in state['functions'] for name in identifiers(group.get('functions'), maximum=100))
            ):
                raise ValueError('功能组结构无效')
        rules = state.get('join_rules', [])
        if not isinstance(rules, list) or len(rules) > 1000:
            raise ValueError('入群规则结构无效')
        for rule in rules:
            if not isinstance(rule, dict) or rule.get('function') not in state['functions']:
                raise ValueError('入群规则结构无效')
            identifier(rule.get('group'))
        selection_state = {**state, 'function_groups': groups}
        for field in ('grants', 'denies', 'revocations'):
            if not isinstance(state.get(field), list):
                raise ValueError('来源结构无效')
            for record in state[field]:
                if not isinstance(record, dict):
                    raise ValueError('来源结构无效')
                identifier(record.get('id'))
                if record.get('function') not in state['functions']:
                    raise ValueError('来源功能无效')
                if 'function_scope' in record:
                    self._function_members(selection_state, record['function_scope'])
                if record.get('mode', 'snapshot') not in {'snapshot', 'continuous'}:
                    raise ValueError('来源模式无效')
                if record.get('resource_namespace', consumer) != consumer:
                    raise ValueError('来源资源不属于当前消费方')
                if record.get('mode') == 'continuous' and not {'function_scope', 'resource_scope'} <= record.keys():
                    raise ValueError('持续来源缺少显式范围')
                if 'functions' in record and any(name not in state['functions'] for name in identifiers(record['functions'], maximum=100)):
                    raise ValueError('来源功能范围无效')
                if 'resource_scope' in record:
                    self._resource_selection(selection_state, consumer, record['resource_scope'])
                for name in ('group', 'member'):
                    if not isinstance(record.get(name), str) or len(record[name]) > 256:
                        raise ValueError('来源身份无效')
                if field != 'denies':
                    identifier(record.get('cycle'))
                    identifiers(record.get('resources'), maximum=5000)
                    if 'expires_at' not in record:
                        raise ValueError('授权来源缺少明确期限')
                    expiry(record['expires_at'])
                    if type(record.get('invoke')) is not bool:
                        raise ValueError('调用资格无效')
                    if 'basis' in record and (
                        record['basis'] != 'native_join' or not isinstance(record.get('join'), dict) or not isinstance(record['join'].get('event_id'), str)
                    ):
                        raise ValueError('入群来源依据无效')
        for record in state.get('delegations', []):
            if not isinstance(record, dict):
                raise ValueError('委托记录结构无效')
            identifier(record.get('id'))
            if record.get('action') not in {'grant', 'revoke'} or record.get('result') not in {'existing', 'no_source'}:
                raise ValueError('委托记录结构无效')
            identifier(record.get('function'))
            identifier(record.get('group'))
            identifier(record.get('member'))
            identifier(record.get('actor'))
            if record.get('source') is not None:
                identifier(record.get('source'))

    async def _scope(self, bot, consumer):
        key = identifier(bot), identifier(consumer)
        if not self._scope_ready(key):
            raise RuntimeError('该消费方授权暂不可用，需要重载并核验')
        if key not in self.scope_states:
            async with self.scope_locks.setdefault(key, asyncio.Lock()):
                if key not in self.scope_states:
                    state = await self._read_row(bot, consumer)
                    if state is None:
                        raise ValueError('消费方尚未注册')
                    try:
                        self._validate_scope(state, consumer)
                    except (ValueError, TypeError, KeyError):
                        self.scope_failed.add(key)
                        raise RuntimeError('该消费方记录结构无效') from None
                    self.scope_states[key] = state
        state = self.scope_states[key]
        state.setdefault('function_groups', {})
        state.setdefault('function_versions', {})
        state.setdefault('shared_version', 0)
        state.setdefault('delegations', [])
        return state

    @staticmethod
    def _resource_selection(state, consumer, scope):
        if scope == {'kind': 'resources', 'ids': []}:
            return []  # explicit invoke-only source, preserved from scoped v1
        return AccessControl._resource_members({**state, 'resources': {consumer: state['resources']}}, consumer, scope)

    def _scoped_resource(self, state, consumer, grant, resource):
        if grant.get('mode', 'snapshot') == 'continuous':
            return resource in self._resource_selection(state, consumer, grant['resource_scope'])
        return resource in grant['resources']

    async def _persist(self, bot, consumer, state, *, functions=None):
        key = bot, consumer
        state['version'] += 1  # audit revision; only relevant qualification revisions change
        if functions is None:
            state['shared_version'] = state['version']
        else:
            for function in functions:
                state.setdefault('function_versions', {})[function] = state['version']
        self.pending_functions[key] = None if functions is None else set(functions)
        self.scope_pending.add(key)
        try:
            await self.store.put(bot, COLLECTION, consumer, state)
        except BaseException as error:
            self.scope_failed.add(key)
            if isinstance(error, (sqlite3.OperationalError, sqlite3.DatabaseError, OSError, RuntimeError)) and not isinstance(error, sqlite3.IntegrityError):
                self.shared_failure = True
            raise
        finally:
            self.scope_pending.discard(key)
            self.pending_functions.pop(key, None)

    async def _persist_delegation(self, bot, consumer, state, record):
        """Durable audit outcome; eligibility revisions stay unchanged."""
        key = bot, consumer
        state['version'] += 1  # audit revision only, no qualification revision changes
        state.setdefault('delegations', []).append(record)
        try:
            await self.store.put(bot, COLLECTION, consumer, state)
        except BaseException as error:
            self.scope_failed.add(key)
            if isinstance(error, (sqlite3.OperationalError, sqlite3.DatabaseError, OSError, RuntimeError)) and not isinstance(error, sqlite3.IntegrityError):
                self.shared_failure = True
            raise

    async def declare(self, bot, consumer, *, owner, functions):
        identifier(bot), identifier(consumer), identifier(owner)
        if not isinstance(functions, dict) or not 1 <= len(functions) <= 100:
            raise ValueError('请声明 1 至 100 个功能及默认策略')
        defaults = {identifier(name): policy(value) for name, value in functions.items()}
        key = bot, consumer
        if not self._scope_ready(key):
            raise RuntimeError('授权存储未就绪')
        async with self.scope_locks.setdefault(key, asyncio.Lock()):
            state = self.scope_states.get(key) or await self._read_row(bot, consumer)
            if state is None:
                state = {
                    'schema_version': 1,
                    'id': consumer,
                    'owner': owner,
                    'version': 0,
                    'functions': {},
                    'function_groups': {},
                    'resources': {},
                    'grants': [],
                    'denies': [],
                    'revocations': [],
                    'delegations': [],
                }
            try:
                self._validate_scope(state, consumer)
            except (ValueError, TypeError, KeyError):
                self.scope_failed.add(key)
                raise RuntimeError('该消费方记录结构无效') from None
            if len(set(state['functions']) | set(defaults)) > 100:
                raise ValueError('每消费方最多100个已声明功能')
            if state['owner'] != owner:
                raise ValueError('消费方标识已由其他安装者拥有')
            added = set()
            for function, default in defaults.items():
                if function not in state['functions']:
                    state['functions'][function] = default
                    added.add(function)
            state.setdefault('function_groups', {})
            self.scope_states[key] = state
            if added:
                await self._persist(bot, consumer, state, functions=added)
        return await self.access_snapshot(bot, consumer)

    async def declare_resources(self, bot, consumer, resources):
        if not isinstance(resources, list) or len(resources) > 5000:
            raise ValueError('资源清单须为最多 5000 项列表')
        inventory = {}
        for row in resources:
            if not isinstance(row, dict) or set(row) - {'id', 'groups', 'enabled'} or type(row.get('enabled', True)) is not bool:
                raise ValueError('资源字段无效')
            native = identifier(row.get('id'))
            if native in inventory:
                raise ValueError('资源标识重复')
            inventory[native] = {'id': native, 'groups': identifiers(row.get('groups', [])), 'enabled': row.get('enabled', True)}
        state = await self._scope(bot, consumer)
        async with self.scope_locks.setdefault((bot, consumer), asyncio.Lock()):
            if state['resources'] != inventory:
                removed = set(state['resources']) - set(inventory)
                for grant in tuple(state['grants']):
                    lost = removed.intersection(grant['resources'])
                    if grant.get('mode', 'snapshot') == 'snapshot' and lost:
                        state['revocations'].append(
                            {**copy.deepcopy(grant), 'resources': sorted(lost), 'partial': True, 'reason': 'resource_removed', 'revoked_at': self.clock()}
                        )
                        grant['resources'] = [key for key in grant['resources'] if key not in removed]
                state['resources'] = inventory
                await self._persist(bot, consumer, state)

    async def access_snapshot(self, bot, consumer):
        result = copy.deepcopy(await self._scope(bot, consumer))
        result['generation'] = self.generation
        return result

    def _retire(self, state, grants, reason, *, actor=None):
        for grant in grants:
            retired = {**copy.deepcopy(grant), 'reason': reason, 'revoked_at': self.clock()}
            if actor is not None:
                retired['revoked_by'] = actor
            state['revocations'].append(retired)
            state['grants'].remove(grant)

    def _new_grant(self, state, consumer, function, group, member, proof, data):
        mode = data.get('mode', 'snapshot')
        if mode not in {'snapshot', 'continuous'} or 'resources' in data and 'resource_scope' in data:
            raise ValueError('须选择 snapshot/continuous，资源表达不可混用')
        function_scope = copy.deepcopy(data.get('function_scope', {'kind': 'function', 'id': function}))
        resource_scope = copy.deepcopy(data.get('resource_scope', {'kind': 'resources', 'ids': identifiers(data.get('resources', []))}))
        functions = self._function_members(state, function_scope)
        resources = self._resource_selection(state, consumer, resource_scope)
        if (
            mode == 'snapshot'
            and not functions
            or any(resource not in state['resources'] for resource in resources)
            or type(data.get('invoke', True)) is not bool
        ):
            raise ValueError('一次授权须含当前功能，资源须已声明，invoke 须为布尔值')
        return {
            'id': uuid4().hex,
            'function': function,
            'group': group,
            'member': member,
            'cycle': proof['member']['cycle'],
            'resources': resources,
            'functions': functions,
            'function_scope': function_scope,
            'resource_scope': resource_scope,
            'resource_namespace': consumer,
            'mode': mode,
            'invoke': data.get('invoke', True),
            'expires_at': expiry(data.get('expires_at')),
            'created_at': self.clock(),
        }

    def _matching_grants(self, state, function, group, member, *, source=None):
        return [
            grant for grant in state['grants']
            if (grant['group'], grant['member']) == (group, member)
            and (grant['id'] == source if source else self._source_matches_function(state, grant, function))
        ]

    def _affected_functions(self, state, grants):
        return {name for name in state['functions'] if any(self._source_matches_function(state, grant, name) for grant in grants)}

    def _denials(self, state, function, group, member):
        return [
            d
            for d in state['denies']
            if function in self._function_members(state, d.get('function_scope', {'kind': 'function', 'id': d['function']}))
            and d['group'] in {'', group}
            and d['member'] in {'', member}
        ]

    def _delegation_record(self, action, function, group, member, actor, source, result):
        return {
            'id': uuid4().hex,
            'action': action,
            'function': function,
            'group': group,
            'member': member,
            'actor': actor,
            'source': source,
            'result': result,
            'created_at': self.clock(),
        }

    @asynccontextmanager
    async def member_access_write(
        self, bot, consumer, operation, *, function, group, member, actor, version, actor_fact, target_fact,
    ):
        """Reserve a single scoped write. Run the consumer's final check before awaiting commit.

        The commit uses the version from evaluate() and facts for both members.
        It returns None when those inputs are stale. Only persistence can yield
        between checking the facts and applying the mutation. An idempotent grant
        (an equivalent source already exists) and a zero-source revocation append
        a durable ``delegations`` audit record, so the owner can review the actor,
        group, member, source, action, time and outcome; eligibility revisions and
        source idempotency are preserved.
        """
        identifier(function), identifier(group), identifier(member), identifier(actor)
        if operation not in {'grant', 'revoke'} or actor == member:
            raise ValueError('委托授权操作或成员无效')
        for fact, native in ((actor_fact, actor), (target_fact, member)):
            if (fact['bot'], fact['group'], fact['member_id']) != (bot, group, native):
                raise ValueError('群事实与操作范围不匹配')

        state = await self._scope(bot, consumer)
        if function not in state['functions']:
            raise ValueError('消费方功能尚未声明')
        key = bot, consumer
        async with self.scope_locks.setdefault(key, asyncio.Lock()):
            available = True

            async def commit():
                nonlocal available
                if not available:
                    raise RuntimeError('授权写入凭据已失效')
                available = False
                if not self._scope_ready(key) or version != (self.generation, state['version']):
                    return None
                facts = self._facts()
                if not facts.fact_current(actor_fact) or actor_fact['member']['status'] != 'present':
                    return None
                verified = facts.fact_current(target_fact) and target_fact['member']['status'] == 'present'
                grants = self._matching_grants(state, function, group, member)
                if operation == 'grant':
                    joined = (
                        not verified and (consumer, function) == ('ninja3', 'query')
                        and state['functions'][function]['kind'] == 'explicit'
                        and facts.pending_join_current(target_fact)
                    )
                    if (
                        not (verified or joined) or group not in state['functions'][function]['groups']
                        or target_fact['member'].get('bot') is True
                        or member in get_blacklist_map(bot, 'user') or group in get_blacklist_map(bot, 'group')
                        or self._denials(state, function, group, member)
                    ):
                        return None
                    data = {'mode': 'continuous', 'resource_scope': {'kind': 'all'}}
                    grant = self._new_grant(state, consumer, function, group, member, target_fact, data)
                    if joined:
                        grant['basis'] = 'native_join'
                        grant['join'] = {k: target_fact['join'][k] for k in ('event_id', 'timestamp', 'sequence', 'session_id')}
                    for existing in grants:
                        if existing.get('basis') == 'native_join':
                            join = target_fact.get('join')
                            if (consumer, function) != ('ninja3', 'query') or not (
                                join and existing['join']['event_id'] == join['event_id']
                                or verified and existing['cycle'] == target_fact.get('confirmed_join_cycle')
                            ):
                                continue
                        elif not verified:
                            continue
                        if all(
                            existing[field] == grant[field]
                            for field in ('cycle', 'function_scope', 'resource_scope', 'mode', 'invoke', 'expires_at')
                        ):
                            await self._persist_delegation(
                                bot, consumer, state,
                                self._delegation_record('grant', function, group, member, actor, existing['id'], 'existing'),
                            )
                            return {'id': existing['id'], 'existing': True}
                    grant['granted_by'] = actor
                    state['grants'].append(grant)
                    result = {'id': grant['id'], 'existing': False}
                else:
                    if not verified and not facts.join_current(target_fact):
                        return None
                    if self._affected_functions(state, grants) - {function}:
                        raise ValueError('含跨功能来源，请由主人处理')
                    result = {'revoked': [grant['id'] for grant in grants]}
                    if not grants:
                        await self._persist_delegation(
                            bot, consumer, state,
                            self._delegation_record('revoke', function, group, member, actor, None, 'no_source'),
                        )
                        return result
                    self._retire(state, grants, 'delegated_revoked', actor=actor)
                await self._persist(bot, consumer, state, functions={function})
                return result

            try:
                yield commit
            finally:
                available = False

    async def _bulk_access(self, bot, consumer, operation, function, group, member, data):
        if member:
            raise ValueError('批量成员不可与单成员字段混用')
        values = dict(data)
        members = values.pop('members', None)
        if not isinstance(members, list) or not 1 <= len(members) <= 500:
            raise ValueError('批量须有 1 至 500 个明确成员')
        items = []
        for target in members:
            native = ''
            try:
                if not isinstance(target, dict) or set(target) != {'member'}:
                    raise ValueError('批量目标须为 member 群原生身份对象')
                native = identifier(target['member'])
                result = await self.manage_access(bot, consumer, operation, function=function, group=group, member=native, **values)
                items.append({'member': native, 'status': 'saved', 'result': result})
            except (ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error, OSError) as error:
                items.append({'member': native, 'status': 'failed', 'error': str(error)})
        success = sum(item['status'] == 'saved' for item in items)
        return {'items': items, 'summary': {'success': success, 'failed': len(items) - success}}

    async def manage_access(self, bot, consumer, operation, *, function, group='', member='', **data):
        if operation in {'bulk_grant', 'bulk_revoke', 'bulk_expiry'}:
            return await self._bulk_access(bot, consumer, operation[5:], function, group, member, data)
        expected_version = data.pop('_expected_version', None)
        expected_valid_until = data.pop('_expected_valid_until', None)
        expected_fact = data.pop('_expected_fact', None)
        state = await self._scope(bot, consumer)
        if identifier(function) not in state['functions']:
            raise ValueError('消费方功能尚未声明')
        if group:
            identifier(group)
        if member:
            identifier(member)
        allowed = {
            'policy': {'policy'},
            'grant': {'resources', 'invoke', 'expires_at', 'function_scope', 'resource_scope', 'mode'},
            'function_group': {'id', 'functions'},
            'revoke': {'source'},
            'deny': {'function_scope'},
            'allow': {'function_scope', 'source'},
            'expiry': {'source', 'expires_at'},
            'adopt_legacy': {'source'},
            'join_rule': {'enabled'},
        }
        if operation not in allowed or set(data) - allowed[operation]:
            raise ValueError('授权操作或字段无效')
        proof = None
        if operation in {'grant', 'adopt_legacy'}:
            identifier(group), identifier(member)
            proof = await self._facts().fact(bot, group, member)
            if not proof['usable'] or proof['member']['status'] != 'present':
                raise ValueError('请先通过群状态核验成员当前在群')
        async with self.scope_locks.setdefault((bot, consumer), asyncio.Lock()):
            if expected_version is not None and state['version'] != expected_version:
                raise ValueError('授权状态已变化')
            if expected_valid_until is not None and self.clock() >= expected_valid_until:
                raise ValueError('授权状态已变化')
            if expected_fact is not None and not self._facts().fact_current(expected_fact, require_usable=False):
                raise ValueError('授权状态已变化')
            result = None
            affected = {function}
            if operation == 'policy':
                state['functions'][function] = policy(data.get('policy'))
            elif operation == 'join_rule':
                # Only future trusted native joins are affected; existing sources stay until revoked.
                if type(data.get('enabled')) is not bool:
                    raise ValueError('入群规则须指定 enabled 布尔值')
                identifier(group)
                rules = [r for r in state.get('join_rules', []) if (r['function'], r['group']) != (function, group)]
                if data['enabled']:
                    rules.append({'function': function, 'group': group, 'created_at': self.clock()})
                state['join_rules'] = rules
                affected = set()
                result = {'join_rules': copy.deepcopy(rules)}
            elif operation == 'function_group':
                group_id = identifier(data.get('id'))
                functions = identifiers(data.get('functions'), maximum=100)
                if any(name not in state['functions'] for name in functions):
                    raise ValueError('功能组只能包含该消费方已声明功能')
                affected = set(functions) | set(state['function_groups'].get(group_id, {}).get('functions', []))
                state['function_groups'][group_id] = {'id': group_id, 'functions': functions}
            elif operation == 'grant':
                assert proof is not None
                if not self._facts().fact_current(proof):
                    raise ValueError('群事实已变化，请重新核验')
                result = self._new_grant(state, consumer, function, group, member, proof, data)
                state['grants'].append(result)
                affected = set(result['functions'])
            elif operation == 'adopt_legacy':
                # Owner re-anchors imported sources to the member's current, verified cycle.
                grants = [
                    g
                    for g in state['grants']
                    if g['group'] == group and g['member'] == member and g['cycle'].startswith(LEGACY_CYCLE) and data.get('source', g['id']) == g['id']
                ]
                if not grants:
                    raise ValueError('该成员没有待恢复的迁移来源')
                if not self._facts().fact_current(proof):
                    raise ValueError('群事实已变化，请重新核验')
                for grant in grants:
                    grant.update(cycle=proof['member']['cycle'], adopted_at=self.clock())
                affected = self._affected_functions(state, grants)
                result = {'adopted': [g['id'] for g in grants]}
            elif operation in {'revoke', 'expiry'}:
                grants = self._matching_grants(state, function, group, member, source=data.get('source'))
                affected = self._affected_functions(state, grants)
                if operation == 'revoke':
                    self._retire(state, grants, 'owner_revoked')
                else:
                    if 'expires_at' not in data or not grants:
                        raise ValueError('须明确现存来源和 expires_at')
                    value = expiry(data['expires_at'])
                    for grant in grants:
                        grant['expires_at'] = value
            else:
                function_scope = copy.deepcopy(data.get('function_scope', {'kind': 'function', 'id': function}))
                affected = set(self._function_members(state, function_scope))
                target = {'function': function, 'group': group, 'member': member, 'function_scope': function_scope}
                matches = [
                    d
                    for d in state['denies']
                    if d['group'] == group
                    and d['member'] == member
                    and (
                        d['id'] == data['source']
                        if data.get('source')
                        else d.get('function_scope', {'kind': 'function', 'id': d['function']}) == function_scope
                    )
                ]
                if operation == 'allow':
                    affected |= {
                        name
                        for name in state['functions']
                        if any(name in self._function_members(state, d.get('function_scope', {'kind': 'function', 'id': d['function']})) for d in matches)
                    }
                if operation == 'deny' and not matches:
                    state['denies'].append({'id': uuid4().hex, **target})
                elif operation == 'allow':
                    state['denies'] = [d for d in state['denies'] if d not in matches]
            await self._persist(bot, consumer, state, functions=affected)
            return copy.deepcopy(result) if result else {'version': state['version']}

    async def _facts_changed(self, change):
        bot, group = change['bot'], change['group']
        source = self.fact_source
        if source is None:
            raise RuntimeError('群事实来源已失效')
        # Read all owned rows, including consumers not yet used in this process.
        try:
            consumers = await self.store.keys(bot, COLLECTION)
        except (sqlite3.Error, OSError, RuntimeError):
            self.shared_failure = True
            raise
        for consumer in consumers:
            try:
                identifier(consumer)
            except ValueError:
                self.scope_failed.add((bot, consumer))
                continue
            if (bot, consumer) in self.scope_failed:
                continue
            try:
                state = await self._scope(bot, consumer)
            except RuntimeError:
                if self.shared_failure:
                    raise
                continue
            async with self.scope_locks.setdefault((bot, consumer), asyncio.Lock()):
                # Only facts group_state accepted revoke: a departure or a new membership
                # cycle. Rejected native events and Bot add/removal merely pause the
                # sources until the members are verified again.
                targets = []
                for grant in state['grants']:
                    if grant['group'] == group:
                        proof = await source.fact(bot, group, grant['member'])
                        fact = proof['member'] or {}
                        # Imported legacy sources wait for owner adoption; only a real leave retires them.
                        if (
                            fact.get('status') == 'left'
                            or fact.get('cycle')
                            and fact['cycle'] != grant['cycle']
                            and not grant['cycle'].startswith(LEGACY_CYCLE)
                        ):
                            targets.append(grant)
                added = await self._join_grants(source, bot, consumer, state, change) if change.get('reason') == 'GROUP_MEMBER_ADD' else []
                if targets or added:
                    self._retire(state, targets, 'group_lifecycle')
                    state['grants'].extend(added)
                    try:
                        await self._persist(
                            bot,
                            consumer,
                            state,
                            functions={
                                name for name in state['functions'] if any(self._source_matches_function(state, grant, name) for grant in targets + added)
                            },
                        )
                    except BaseException as error:
                        # A source that failed to persist never stays usable in memory
                        # (the consumer is quarantined until reload either way).
                        for grant in added:
                            if grant in state['grants']:
                                state['grants'].remove(grant)
                        if isinstance(error, sqlite3.IntegrityError):
                            # This consumer remains quarantined; shared group facts
                            # and unrelated consumers can still finish their update.
                            continue
                        raise

    async def _join_grants(self, source, bot, consumer, state, change):
        """Sources for one trusted native join under this consumer's rules; called under its scope lock.

        The only automatic path: the group-state notification of that very join, while
        its basis is current. Denial, blacklist, a closed policy scope, or an earlier
        source or revocation for the same join event add nothing.
        """
        native = change.get('native') or {}
        group, member, event_id = change['group'], native.get('member_openid'), native.get('event_id')
        rules = [r for r in state.get('join_rules', []) if r['group'] == group]
        if not rules or not member or not event_id:
            return []
        join = await source.native_join(bot, group, member)
        if not join or join['event_id'] != event_id:
            return []
        if member in get_blacklist_map(bot, 'user') or group in get_blacklist_map(bot, 'group'):
            return []
        recorded = {
            (r.get('join') or {}).get('event_id') for field in ('grants', 'revocations') for r in state[field] if r['member'] == member and r['group'] == group
        }
        added = []
        for rule in rules:
            function = rule['function']
            denied = any(
                function in self._function_members(state, d.get('function_scope', {'kind': 'function', 'id': d['function']}))
                and d['group'] in {'', group}
                and d['member'] in {'', member}
                for d in state['denies']
            )
            if denied or group not in state['functions'][function]['groups'] or event_id in recorded:
                continue
            resource_scope = {'kind': 'all'}
            added.append(
                {
                    'id': uuid4().hex,
                    'function': function,
                    'group': group,
                    'member': member,
                    'cycle': join['cycle'],
                    'resources': self._resource_selection(state, consumer, resource_scope),
                    'functions': [function],
                    'function_scope': {'kind': 'function', 'id': function},
                    'resource_scope': resource_scope,
                    'resource_namespace': consumer,
                    'mode': 'continuous',
                    'invoke': True,
                    'expires_at': None,
                    'created_at': self.clock(),
                    'basis': 'native_join',
                    'join': {key: join[key] for key in ('event_id', 'timestamp', 'sequence', 'session_id')},
                }
            )
        return added

    async def import_legacy(self, bot, consumer, function, *, legacy_function=None):
        """Carry one legacy function's sources into a scoped consumer without widening access.

        Grants keep IDs, expiry, resources that still exist and mode, but are bound
        to ``legacy:<old cycle>`` so they stay inactive until the owner adopts them
        for a currently verified member (``adopt_legacy``). Denies and revocation
        history are carried; legacy whitelisted groups only seed an empty policy.
        Re-running skips records already present.
        """
        legacy_function = legacy_function or function
        legacy = await self._state(bot)
        await self._scope(bot, consumer)  # Load before taking the same scope lock.
        report = {'grants': 0, 'denies': 0, 'revocations': 0, 'policy_groups': [], 'skipped': 0, 'dropped_resources': 0}

        def check_shape(record):
            # Reject shapes the conversion would trip on (or silently misread).
            if (
                not isinstance(record, dict)
                or any(not isinstance(record.get(k, {}), dict) for k in ('function_scope', 'resource_scope'))
                or any(not isinstance(record.get(k, []), list) for k in ('resources', 'functions'))
                or not isinstance(record.get('resource_scope', {}).get('ids', []), list)
            ):
                raise ValueError('旧授权记录结构无效')

        def covers(record):
            check_shape(record)  # Every legacy grant, revocation and deny passes here first.
            scope = record.get('function_scope', {'kind': 'function', 'id': record.get('function')})
            return record.get('function') == legacy_function or scope.get('kind') == 'all' or legacy_function in record.get('functions', [])

        def source(record, *, revoked=False):
            resources = [r for r in record.get('resources', []) if r in state['resources']]
            report['dropped_resources'] += len(record.get('resources', [])) - len(resources)
            scope = record.get('resource_scope', {'kind': 'resources', 'ids': resources})
            if scope.get('kind') == 'resources':
                scope = {'kind': 'resources', 'ids': [r for r in scope.get('ids', []) if r in state['resources']]}
            converted = {
                'id': identifier(record['id']),
                'function': function,
                'group': identifier(record['group']),
                'member': identifier(record['member']),
                'cycle': LEGACY_CYCLE + str(record.get('cycle', 'unknown'))[:200],
                'resources': resources,
                'functions': [function],
                'function_scope': {'kind': 'function', 'id': function},
                'resource_scope': scope,
                'resource_namespace': consumer,
                'mode': record.get('mode', 'snapshot'),
                'invoke': bool(record.get('invoke', True)),
                'expires_at': expiry(record.get('expires_at')),
                'created_at': record.get('created_at', self.clock()),
                'imported_from': 'legacy',
            }
            if revoked:
                converted.update(revoked_at=record.get('revoked_at'), reason=record.get('reason', 'legacy_revoked'))
            return converted

        async with self.scope_locks.setdefault((bot, consumer), asyncio.Lock()):
            # Management and migration share this lock. Read only after earlier
            # writers finish, including revocations and failed/cancelled writes.
            current = await self._scope(bot, consumer)
            state = copy.deepcopy(current)
            if function not in state['functions']:
                raise ValueError('消费方功能尚未声明')
            known = {r['id'] for field in ('grants', 'denies', 'revocations') for r in state[field]}
            for field, revoked in (('revocations', True), ('grants', False)):
                for record in legacy.get(field, []):
                    if not covers(record) or record.get('resource_namespace', record.get('function')) not in {legacy_function, None}:
                        continue
                    if record['id'] in known:
                        report['skipped'] += 1
                        continue
                    state[field].append(source(record, revoked=revoked))
                    known.add(record['id'])
                    report[field] += 1
            for record in legacy.get('denies', []):
                if not covers(record):
                    continue
                if record['id'] in known:
                    report['skipped'] += 1
                    continue
                legacy_scope = record.get('function_scope', {}).get('kind')
                state['denies'].append(
                    {
                        'id': identifier(record['id']),
                        'function': function,
                        'group': record.get('group', ''),
                        'member': record.get('member', ''),
                        'function_scope': {'kind': 'all'} if legacy_scope == 'all' else {'kind': 'function', 'id': function},
                    }
                )
                known.add(record['id'])
                report['denies'] += 1
            groups = sorted(json.loads(key)[0] for key, enabled in legacy.get('whitelist', {}).items() if enabled and json.loads(key)[1] == legacy_function)
            if groups and not state['functions'][function]['groups']:
                state['functions'][function] = policy({**state['functions'][function], 'groups': groups})
                report['policy_groups'] = groups
            # A bad legacy record aborts the whole import.
            self._validate_scope(state, consumer)
            current.clear()
            current.update(state)
            await self._persist(bot, consumer, current)
        return report

    async def evaluate(self, bot, consumer, function, group, member, resource='', *, action='view', framework_allowed=True, verified_authority=None):
        """A trusted consumer may supply a synchronous gate for its own verified role."""
        return await self._evaluate(
            bot, consumer, function, group, member, resource,
            action=action, framework_allowed=framework_allowed, verified_authority=verified_authority,
        )

    async def _evaluate(
        self, bot, consumer, function, group, member, resource='', *, action='view', framework_allowed=True, proof=None, verified_authority=None,
    ):
        if action not in {'invoke', 'view'}:
            raise ValueError('动作须为 invoke/view')
        state = await self._scope(bot, consumer)
        configured = state['functions'].get(function)
        if configured is None:
            raise ValueError('消费方功能尚未声明')
        result = {
            'bot': bot,
            'consumer': consumer,
            'function': function,
            'group': group,
            'member': member,
            'resource': resource,
            'action': action,
            'generation': self.generation,
            'version': state['version'],
            'function_revision': state.get('function_versions', {}).get(function, 0),
            'shared_revision': state.get('shared_version', 0),
            'allowed': False,
            'reason': '',
            'sources': [],
            'evaluated_at': self.clock(),
            'valid_until': None,
            'retryable': False,
        }
        blocked = not framework_allowed or member in get_blacklist_map(bot, 'user') or group and group in get_blacklist_map(bot, 'group')
        denies = self._denials(state, function, group, member)
        if denies:
            result['denies'] = copy.deepcopy(denies)
        if blocked:
            result['reason'] = 'framework_denied'
        elif denies:
            result['reason'] = 'denied'
        elif group not in configured['groups'] if group else not configured['private']:
            result['reason'] = 'scope_disabled'
        elif resource and (resource not in state['resources'] or not state['resources'][resource]['enabled']):
            result['reason'] = 'resource_disabled'
        elif configured['kind'] == 'public':
            result.update(allowed=True, reason='public')
        elif configured['kind'] == 'owner':
            result.update(allowed=member in (cfg.get_bot_config(bot) or {}).get('owner_ids', []), reason='owner_required')
        elif not group:
            result['reason'] = 'group_context_required'
        else:
            try:
                source = self._facts()
                proof = proof or await source.fact(bot, group, member)
            except RuntimeError:
                result['reason'] = 'group_facts_unavailable'
                return result
            result['fact'] = proof
            row = proof['member'] or {}
            result.update(membership=row.get('status', 'unknown'), cycle=row.get('cycle'), role=row.get('member_role'))
            paused = proof.get('reason') if not proof['usable'] else ''
            if paused in {'recovery_processing', 'persistence_pending'}:
                result.update(reason='group_facts_processing', retryable=True)
            elif paused == 'recovery_required':
                result['reason'] = 'group_facts_recovery_required'
            elif row.get('status') == 'left':
                result['reason'] = 'member_left'
            elif (configured['kind'] != 'explicit' or not proof.get('join')) and (not proof['usable'] or row.get('status') != 'present'):
                # Only explicit native-join sources accept a member backed by a current join basis alone.
                result['reason'] = 'membership_unverified'
            elif configured['kind'] == 'group':
                result.update(allowed=True, reason='group_member')
            elif configured['kind'] == 'members':
                result.update(allowed=member in configured['members'], reason='member_policy')
            elif configured['kind'] == 'role':
                result.update(allowed=row.get('member_role') in configured['roles'], reason='role_policy')
            elif proof['usable'] and row.get('status') == 'present' and verified_authority is not None and verified_authority():
                result.update(allowed=True, reason='verified_authority', authority_gate=verified_authority)
            else:
                verified = proof['usable'] and row.get('status') == 'present'
                join = proof.get('join')
                confirmed_cycle = proof.get('confirmed_join_cycle') if (consumer, function) == ('ninja3', 'query') and verified else None
                matching = [
                    g for g in state['grants']
                    if self._source_matches_function(state, g, function) and g['group'] == group and g['member'] == member
                ]

                def counts(grant):
                    if grant.get('basis') == 'native_join':
                        return grant['cycle'] == confirmed_cycle or (
                            bool(join) and grant['cycle'] == join['cycle'] and grant['join']['event_id'] == join['event_id']
                        )
                    return verified and grant['cycle'] == row.get('cycle')

                grants = [grant for grant in matching if counts(grant)]
                if not verified:
                    result['fact_kind'] = 'native_join'
                current = [g for g in grants if g['expires_at'] is None or self.clock() < g['expires_at']]
                result['sources'] = [{**copy.deepcopy(g), 'status': 'active' if g in current else 'expired'} for g in grants]
                invoke = [g for g in current if g['invoke']]
                viewing = [g for g in current if self._scoped_resource(state, consumer, g, resource)]
                if invoke and (action == 'invoke' or viewing):
                    deadlines = [max(float('inf') if g['expires_at'] is None else g['expires_at'] for g in invoke)]
                    if action != 'invoke':
                        deadlines.append(max(float('inf') if g['expires_at'] is None else g['expires_at'] for g in viewing))
                    deadline = min(deadlines)
                    result.update(allowed=True, reason='explicit', valid_until=None if deadline == float('inf') else deadline)
                    if confirmed_cycle and not join and any(g.get('basis') == 'native_join' for g in current):
                        result.update(join_recovered=True, fact_kind='confirmed_join')
                else:
                    result['reason'] = 'expired' if grants and not current else 'no_explicit_permission' if verified or grants else 'membership_unverified'
                    if (consumer, function) == ('ninja3', 'query') and not confirmed_cycle and any(
                        g.get('basis') == 'native_join' and g['cycle'] == row.get('cycle') and g not in grants
                        and (g['expires_at'] is None or self.clock() < g['expires_at']) for g in matching
                    ):
                        result['join_recovery_pending'] = True
        if result['allowed'] and not self.decision_current(bot, result):
            result.update(allowed=False, reason='state_changed')
        return result

    async def audience_report(self, bot, consumer, function, group, resource='', *, actions=('view',)):
        """Whole-group report, every Bot included; check ``report_current`` before sending."""
        return await self.audience.report(bot, consumer, function, group, resource, actions=actions)

    def report_current(self, bot, report, *, consumer, function, group, resource, actions):
        """Final non-awaiting gate; pass the context of the send actually being made."""
        return self.audience.current(bot, report, consumer=consumer, function=function, group=group, resource=resource, actions=actions)

    def report_facts_current(self, bot, report, *, consumer, function, group, resource, actions):
        """Only the group-fact part of a report (roster, members, roles, recovery) is unchanged."""
        return self.audience.facts_current(bot, report, consumer=consumer, function=function, group=group, resource=resource, actions=actions)

    def member_current(self, bot, report, member, *, consumer, function, group, resource, actions):
        return self.audience.member_current(bot, report, member, consumer=consumer, function=function, group=group, resource=resource, actions=actions)

    async def binding_snapshot(self, bot):
        return await self.bindings.manage(bot, 'binding_list', {}, 'internal_owner')

    async def private_contexts(self, bot, consumer, function, private_id, *, group='', resource='', action='invoke'):
        return await self.bindings.contexts(bot, consumer, function, private_id, group=group, resource=resource, action=action)

    async def member_context(self, bot, consumer, function, group, member, resource='', *, action='view'):
        """Group member's current decision plus their owner-confirmed private identity.

        For consumers that answer a group question privately. Check the returned
        context with ``context_current`` right before the private send.
        """
        decision = await self.evaluate(bot, consumer, function, group, member, resource, action=action)
        if not decision['allowed']:
            return {'context': None, 'reason': decision['reason']}
        return await self.bindings.member_context(bot, decision)

    def context_current(self, bot, context):
        return self.bindings.current(bot, context)

    def decision_current(self, bot, decision):
        if not isinstance(decision, dict) or not decision.get('allowed'):
            return False
        if 'consumer' not in decision:
            return super().decision_current(bot, decision)
        key = bot, decision['consumer']
        state = self.scope_states.get(key)
        if not (
            self._scope_ready(key)
            and (key not in self.scope_pending or self.pending_functions.get(key) is not None and decision.get('function') not in self.pending_functions[key])
            and state
            and decision.get('bot') == bot
            and decision.get('generation') == self.generation
            and decision.get('function_revision') == state.get('function_versions', {}).get(decision.get('function'), 0)
            and decision.get('shared_revision') == state.get('shared_version', 0)
            and decision.get('allowed')
            and (decision.get('valid_until') is None or self.clock() < decision['valid_until'])
        ):
            return False
        if decision.get('member') in get_blacklist_map(bot, 'user') or decision.get('group') in get_blacklist_map(bot, 'group'):
            return False
        if state['functions'][decision['function']]['kind'] == 'owner' and decision['member'] not in (cfg.get_bot_config(bot) or {}).get('owner_ids', []):
            return False
        if decision.get('reason') == 'verified_authority' and not decision['authority_gate']():
            return False
        if 'fact' in decision:
            source = self.group_state()
            if decision.get('fact_kind') == 'native_join':
                return bool(source and getattr(source, 'join_current', None) and source.join_current(decision['fact']))
            if decision.get('fact_kind') == 'confirmed_join':
                return bool(source and source.confirmed_join_current(decision['fact']))
            return bool(source and source.fact_current(decision['fact']))
        return True
