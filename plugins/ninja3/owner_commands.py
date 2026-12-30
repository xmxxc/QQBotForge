"""Owner @-mention short commands in a group and reusable confirmation buttons.

``@Bot <命令> @成员``: the target is the single native member ID in the platform
``mentions`` payload and the group is the current group; typed names or IDs are
never identities. Display names (#141) only decorate the replies.
"""

import sqlite3
import time
from uuid import uuid4

from core.base.config import cfg
from core.base.logger import PLUGIN, get_logger
from core.display import display_group

from . import service

log = get_logger(PLUGIN, '忍者必须死3')
COMMANDS = ('授权', '撤销', '拉黑', '解除拉黑', '为什么', '确认在群')
CONFIRM_TTL = 300
_UNSET = object()
WHY = {
    'no_explicit_permission': '未授权，可发送“授权 @成员”',
    'expired': '授权已到期',
    'membership_unverified': '成员在群事实待核验，可发送“确认在群 @成员”',
    'member_left': '成员已离群',
    'group_facts_unavailable': '群状态未启用',
    'group_facts_recovery_required': '群状态需恢复基线',
    'group_facts_processing': '群状态处理中，请稍后再问',
    'scope_disabled': '本群未在授权范围',
    'resource_disabled': '账号未启用',
    'state_changed': '检查期间状态变化，请再问一次',
    'denied': '在拒绝名单中（拉黑），可发送“解除拉黑 @成员”',
    'framework_denied': '被框架黑名单拦截',
    'owner_required': '仅主人可以查询',
    'group_context_required': '须在群内查询',
}


class Confirmations:
    """【确认】【取消】 buttons bound to one request and its initiating actor.

    A request is valid for five minutes and usable once by an authorized initiator
    in the same Bot and group. Other clicks answer “已失效”. Requests live in
    this process only: a restart or plugin reload invalidates every pending
    button. On 确认 the target state is read again; if it differs from the state
    the owner saw, nothing runs and the owner is asked to start over.
    """

    def __init__(self, plugin, *, prefix='n3', menu=False, authorized=None):
        self.plugin = plugin
        self.prefix = prefix
        self.menu = menu
        self.authorized = authorized or (lambda event, request: plugin.is_owner(event))
        self.pending = {}

    def changed(self, label):
        return '目标状态已变化，请重新发起' if self.menu else f'目标状态已变化，请重新发送“{label} @成员”'

    def invalidate(self, predicate):
        """Drop pending requests for which predicate(request) is true.

        Owns traversal and deletion of the pending dictionary; callers describe
        which requests to retire without reaching into its internal keys.
        """
        for token, request in tuple(self.pending.items()):
            if predicate(request):
                del self.pending[token]

    async def offer(
        self,
        event,
        prompt,
        *,
        label,
        state,
        run,
        business_group=None,
        initiator='发起人',
        fallback='可在后台授权管理页面操作',
        confirm_label='确认',
        emergency_action=False,
        allowed=None,
        on_changed=None,
        before_cancel=None,
        on_cancel=None,
        expected_snapshot=_UNSET,
        delivery_gate=None,
        after=None,
    ):
        """``state`` returns a comparable snapshot; ``run`` receives the click and snapshot."""
        plugin = self.plugin
        now = plugin.clock()
        self.pending = {key: value for key, value in self.pending.items() if value['expires_at'] > now}
        try:
            snapshot = await state()
            if expected_snapshot is not _UNSET and snapshot != expected_snapshot:
                if on_changed is not None:
                    await on_changed(event, delivery_gate=delivery_gate)
                return
        except TargetStateChangedError:
            await plugin.reply(event, self.changed(label))
            return
        token = uuid4().hex
        self.pending[token] = {
            'bot': event.appid,
            'group': event.group_id,
            'business_group': business_group,
            'owner': event.raw_user_id,
            'expires_at': now + CONFIRM_TTL,
            'label': label,
            'snapshot': snapshot,
            'state': state,
            'run': run,
            'emergency_action': emergency_action,
            'allowed': allowed,
            'on_changed': on_changed,
            'after': after,
            'before_cancel': before_cancel,
            'on_cancel': on_cancel,
        }
        # The group allowlist is a UI restriction. Every click is authenticated below.
        permission = {'list': [event.raw_user_id]} if event.group_id else {}
        buttons = [
            [
                {'text': confirm_label, 'type': 1, 'data': f'{self.prefix}:ok:{token}', **permission},
                {'text': '取消', 'type': 1, 'data': f'{self.prefix}:no:{token}', **permission},
            ]
        ]

        def can_deliver():
            return (allowed is None or allowed(event)) and (delivery_gate is None or delivery_gate())

        send_options = {'gate': can_deliver} if allowed is not None or delivery_gate is not None else {}
        markdown = cfg.get_bot_setting(event.appid, 'message.use_markdown', True)
        if markdown:
            actor = '发起人' if allowed is not None else initiator
            outcome = await plugin.reply(event, f'{prompt}\n限{actor}确认，5 分钟内有效。', buttons=buttons, **send_options)
            if outcome in {'stale', 'unavailable'}:
                self.pending.pop(token, None)
                return
            if outcome != 'failed':
                return token  # sent or unknown: the buttons may be live, never duplicate.
        self.pending.pop(token, None)
        await plugin.reply(event, f'按钮暂不可用，本次{label}未执行；{fallback}', **send_options)

    async def click(self, event, accepted, token):
        plugin = self.plugin
        request = self.pending.get(token)
        if request and request['expires_at'] <= plugin.clock():
            self.pending.pop(token, None)
            request = None
        if not (
            request
            and request['bot'] == event.appid
            and request['group'] == event.group_id
            and request['owner'] == event.raw_user_id
            and (request['allowed'](event) if request['allowed'] is not None else self.authorized(event, request))
        ):
            # Someone else's click never consumes the owner's request.
            await plugin.reply(event, '已失效')
            return
        del self.pending[token]
        label = request['label']
        if not accepted:
            # Commit any pending selection before acknowledging; on_cancel is for follow-up UI.
            if request['before_cancel'] is not None:
                try:
                    await request['before_cancel']()
                except TargetStateChangedError:
                    await plugin.reply(event, self.changed(label))
                    return
                except (ValueError, RuntimeError, sqlite3.Error, OSError) as error:
                    log.error(f'[{event.appid}] {label}取消失败: {type(error).__name__}')
                    await plugin.reply(event, f'{label}取消未完成，请检查后台')
                    return
            await plugin.reply(event, '已取消')
            if request['after'] is not None:
                await request['after'](event)
            if request['on_cancel'] is not None:
                await request['on_cancel'](event)
            return
        if not self.menu and not request['emergency_action'] and plugin.emergency.active(event.appid):
            await plugin.owner_private(event.appid, '紧急模式已开启，成员查询与授权操作暂停')
            return
        try:
            changed = await request['state']() != request['snapshot']
            if not changed:
                await request['run'](event, request['snapshot'])
        except TargetStateChangedError:
            changed = True
        except (ValueError, RuntimeError, sqlite3.Error, OSError) as error:
            log.error(f'[{event.appid}] {label}确认失败: {type(error).__name__}')
            await plugin.reply(event, f'{label}未完成：授权或群状态暂不可用，请检查后台')
            return
        if changed and request['on_changed'] is not None:
            await request['on_changed'](event)
        elif changed:
            await plugin.reply(event, self.changed(label))
        elif request['after'] is not None:
            await request['after'](event)


class TargetStateChangedError(Exception):
    """The confirmation target changed before its write could start."""


def mention_target(event):
    """The single native member mentioned besides the Bot, or None."""
    targets = set()
    ambiguous = False
    for mention in event.mentions:
        if not isinstance(mention, dict) or not isinstance(mention.get('id'), str) or not mention['id']:
            continue
        if mention.get('scope') == 'all' or mention.get('is_you') is True or mention.get('bot') is True:
            continue
        # Missing identity flags are not safe to interpret as a member: a
        # malformed Bot mention must never become an authorization target.
        if mention.get('is_you') is not False or mention.get('bot') is not False:
            ambiguous = True
            continue
        targets.add(mention['id'])
    if ambiguous:
        return None
    return next(iter(targets)) if len(targets) == 1 else None


def group_query_denial_scopes(denies, group, member):
    local_count = sum(
        bool(group and member)
        and deny['group'] == group
        and deny['member'] == member
        and deny.get('function_scope', {'kind': 'function', 'id': deny['function']}) == {'kind': 'function', 'id': service.FUNCTION}
        for deny in denies
    )
    return local_count > 0, local_count < len(denies)


class OwnerCommands:
    def __init__(self, plugin):
        self.plugin = plugin

    async def run(self, event, name):
        plugin, bot, group = self.plugin, event.appid, event.group_id
        if plugin.emergency.active(bot):
            if event.is_group and plugin.is_owner(event):
                await plugin.owner_private(bot, '紧急模式已开启，成员查询与授权操作暂停')
            return
        grant = name == '授权'
        if not event.is_group or event.is_channel or not group:
            await plugin.reply(event, '请在要开放的群内发送：授权 @成员' if grant else f'请在群内发送：{name} @成员')
            return
        if not plugin.is_owner(event):
            await plugin.reply(event, '仅主人可以授权' if grant else f'仅主人可以使用“{name} @成员”')
            return
        member = mention_target(event)
        if (event.content or '').strip().removeprefix('/') != name or member is None:
            # Display names and typed IDs are never identities; only the native mention payload is.
            await plugin.reply(event, '请发送“授权”并 @ 一位要授权的成员' if grant else f'请发送“{name}”并 @ 一位成员')
            return
        try:
            acl = plugin.access()
            # The owner's grant; declaration never touches an existing policy scope.
            await plugin.declare(acl, bot)
            facts = acl.group_state()
            if facts is None:
                await plugin.reply(event, f'{name}待处理：群状态模块未启用')
                return
            proof = await facts.fact(bot, group, member)
            if proof['reason'] in service.PAUSED and not (
                name in {'确认在群', '为什么'} and proof['reason'] == 'recovery_required' and proof['member']
            ):
                again = '重新授权' if grant else '重新发送'
                await plugin.reply(event, f'{name}待处理：群状态恢复未完成，请先发送“群状态 恢复”，完成后{again}')
                return
            target = {
                'event': event,
                'acl': acl,
                'facts': facts,
                'proof': proof,
                'member': member,
                'who': await service.member_label(
                    bot, member, next((m.get('username') or '' for m in event.mentions if isinstance(m, dict) and m.get('id') == member), '')
                ),
                'where': await display_group(bot, group),
            }
            await getattr(self, METHODS[name])(target)
        except service.BusinessError as error:
            await plugin.reply(event, f'{name}待处理：{error}')
        except ValueError as error:
            await plugin.reply(event, f'{name}未完成：{error}')
        except (RuntimeError, sqlite3.Error, OSError) as error:
            log.error(f'[{bot}] {name}失败: {type(error).__name__}')
            await plugin.reply(event, f'{name}未完成：授权或群状态存储暂不可用，请检查后台')

    async def execute(self, event, name, group, member, *, confirmations, grant_stamp=None):
        """Menu adapter: original channel Event plus server-selected business group."""
        plugin, bot = self.plugin, event.appid
        if not plugin.is_owner(event):
            await plugin.reply(event, '仅主人可用')
            return
        if plugin.emergency.active(bot):
            await plugin.reply(event, '紧急模式已开启，成员查询与授权操作暂停')
            return
        acl = plugin.access()
        await plugin.declare(acl, bot)
        facts = acl.group_state()
        if facts is None:
            await plugin.reply(event, '群状态模块未启用')
            return
        proof = await facts.fact(bot, group, member)
        if proof['reason'] in service.PAUSED and not (
            name in {'确认在群', '为什么'} and proof['reason'] == 'recovery_required' and proof['member']
        ):
            await plugin.reply(event, '待处理：群状态恢复未完成')
            return
        if name == '授权' and not proof.get('member'):
            await plugin.reply(event, '已记录成员状态已变化，请重新打开主人菜单')
            return
        if grant_stamp and grant_stamp[:2] != (proof['generation'], proof['version']):
            raise TargetStateChangedError
        if not plugin.is_owner(event):
            await plugin.reply(event, '仅主人可用')
            return
        await getattr(self, METHODS[name])(
            {
                'event': event,
                'group': group,
                'member': member,
                'acl': acl,
                'facts': facts,
                'proof': proof,
                'confirmations': confirmations,
                'grant_stamp': grant_stamp,
                'who': await service.member_label(bot, member),
                'where': await display_group(bot, group),
            }
        )

    async def confirm_present(self, t, command):
        """Use the owner's command in this group as in-group evidence; a member's message never is."""
        event, proof = t['event'], t['proof']
        if proof['usable'] and (proof['member'] or {}).get('status') == 'present':
            return proof
        evidence = (
            f'主人在主人菜单选择“{command}”（消息 {event.message_id or "未知"}）'
            if 'group' in t
            else f'主人在本群发送“{command} @成员”（消息 {event.message_id or "未知"}）'
        )
        confirmed = await t['facts'].confirm_member(
            event.appid, t.get('group', event.group_id), t['member'], evidence=evidence[:1000], expected_version=proof['version'],
        )
        if not confirmed.get('reliable'):
            await self.plugin.reply(event, f'{command}待处理：成员在群事实未能确认，请稍后重试')
            return None
        current = await t['facts'].fact(event.appid, t.get('group', event.group_id), t['member'])
        if current['version'] != confirmed['version'] or (current['member'] or {}).get('cycle') != confirmed['cycle']:
            raise service.BusinessError('成员状态已变化，请重新确认')
        return current

    async def grant(self, t):
        from modules.group_state.state import member_departed

        from .group_admin import existing_query_grant, existing_query_message

        plugin, event, acl, member = self.plugin, t['event'], t['acl'], t['member']
        bot, group = event.appid, t.get('group', event.group_id)
        who, where = t['who'], t['where']
        if member_departed(t['proof'].get('member') or {}):
            await plugin.reply(event, '该成员已退群，不能授权。')
            return

        def owner_current():
            return (
                plugin.group_admin.owner_allowed(event, group) and plugin.access_provider() is acl
                and acl.group_state() is t['facts'] and not plugin.emergency.active(bot)
            )

        # An active automatic or delegated grant already covers this request.
        # Merely asking again must not turn a pending join into a verified member.
        decision = await acl.evaluate(bot, service.CONSUMER, service.FUNCTION, group, member, action='invoke')
        stamp = t.get('grant_stamp')
        if grant := existing_query_grant(decision):
            await plugin.reply(
                event, f'{who}在 {where} {existing_query_message(grant)}',
                gate=lambda: owner_current() and acl.decision_current(bot, decision),
            )
            return
        if stamp and stamp[2:] != (decision['generation'], decision['version']):
            await plugin.reply(event, '名单状态已变化，请重新选择成员。')
            return
        if not owner_current() or decision['reason'] in {'state_changed', 'group_facts_processing', 'group_facts_recovery_required', 'group_facts_unavailable'}:
            raise service.BusinessError('群状态已变化，请稍后重试')
        if decision['reason'] in {'denied', 'framework_denied'} and t['proof'].get('join'):
            await plugin.reply(event, '该成员在拒绝名单中，当前不能查询。', gate=owner_current)
            return
        proof = await self.confirm_present(t, '授权')
        if proof is None:
            return
        cycle = (proof['member'] or {}).get('cycle')
        snapshot = await acl.access_snapshot(bot, service.CONSUMER)
        if stamp and stamp[2:] != (snapshot['generation'], snapshot['version']):
            raise TargetStateChangedError
        if not owner_current() or not t['facts'].fact_current(proof):
            raise service.BusinessError('成员状态已变化，请重新确认')
        existing = next(
            (
                g
                for g in snapshot['grants']
                if g['group'] == group
                and g['member'] == member
                and g['cycle'] == cycle
                and all(g.get(key) == value for key, value in service.GRANT.items())
                and g.get('basis') != 'native_join'
            ),
            None,
        )
        source = existing or await acl.manage_access(
            bot, service.CONSUMER, 'grant', function=service.FUNCTION, group=group, member=member,
            _expected_version=snapshot['version'], _expected_fact=proof, **service.GRANT,
        )
        decision = await acl.evaluate(bot, service.CONSUMER, service.FUNCTION, group, member, action='invoke')
        opened = await plugin.store.get(bot, 'groups', group)
        log.info(f'[{bot}] 授权 group={group} member={member} source={source["id"]} existing={existing is not None}')
        lines = [f'{who}已有 {where} 的忍3查询授权' if existing else f'已授权 {who}在 {where} 查询忍3开放账号，长期有效']
        if decision['reason'] in {'denied', 'framework_denied'}:
            lines.append('该成员在拒绝名单中，拒绝优先，当前仍不能查询')
        if not (opened and opened['enabled']):
            lines.append('本群尚未开放，请在后台开放本群及账号后生效')
        await plugin.reply(event, '\n'.join(lines))

    async def revoke(self, t):
        event, acl, member = t['event'], t['acl'], t['member']
        bot, group = event.appid, t.get('group', event.group_id)
        snapshot = await acl.access_snapshot(bot, service.CONSUMER)
        if any(g['group'] == group and g['member'] == member for g in snapshot['grants']):
            await acl.manage_access(bot, service.CONSUMER, 'revoke', function=service.FUNCTION, group=group, member=member)
            log.info(f'[{bot}] 撤销授权 group={group} member={member}')
            message = f'已撤销 {t["who"]}在 {t["where"]} 的忍3查询授权'
        else:
            message = f'{t["who"]}在 {t["where"]} 没有忍3查询授权，无需撤销'
        if await self.plugin.group_admin.identity(bot, group, member) is not None:
            message += '\n该成员仍保有本群忍3管理员身份，查密仍受开放范围、拒绝和暂停限制。'
        await self.plugin.reply(event, message)

    async def deny(self, t):
        event, acl, facts, member = t['event'], t['acl'], t['facts'], t['member']
        bot, group = event.appid, t.get('group', event.group_id)
        plugin, who, where = self.plugin, t['who'], t['where']
        confirmations = t.get('confirmations', plugin.confirmations)
        menu = confirmations.menu
        decision = await acl.evaluate(bot, service.CONSUMER, service.FUNCTION, group, member, action='invoke')
        if decision.get('denies'):
            await plugin.reply(event, f'{who}已在 {where} 的忍3拒绝名单中')
            return

        async def state():
            proof = await facts.fact(bot, group, member)
            decision = await acl.evaluate(bot, service.CONSUMER, service.FUNCTION, group, member, action='invoke')
            # Keep target semantics, not the evaluation timestamp. This
            # catches source edits, natural expiry, applicable global/group
            # denies, membership changes and ACL revisions.
            stable = {
                key: decision.get(key)
                for key in (
                    'allowed',
                    'reason',
                    'valid_until',
                    'sources',
                    'denies',
                    'membership',
                    'cycle',
                    'role',
                    'fact_kind',
                    'version',
                    'generation',
                    'function_revision',
                    'shared_revision',
                )
            }
            fact = proof.get('member') or {}
            stable['proof'] = {
                'usable': proof.get('usable'),
                'reason': proof.get('reason'),
                'status': fact.get('status'),
                'cycle': fact.get('cycle'),
                'member_role': fact.get('member_role'),
            }
            if menu:
                stable['menu_ready'] = (
                    confirmations.plugin.ninja(bot) is plugin
                    and plugin.access_provider() is acl
                    and acl.group_state() is facts
                    and not plugin.emergency.active(bot)
                )
                if not stable['menu_ready']:
                    raise TargetStateChangedError
                stable['fact_revision'] = {key: proof.get(key) for key in ('generation', 'version', 'recovery_revision', 'writer_revision')}
            return stable

        async def run(click, offered_state):
            if menu and not offered_state.get('menu_ready'):
                raise TargetStateChangedError
            write_proof = await facts.fact(bot, group, member)
            if await state() != offered_state:
                raise TargetStateChangedError
            try:
                await acl.manage_access(
                    bot,
                    service.CONSUMER,
                    'deny',
                    function=service.FUNCTION,
                    group=group,
                    member=member,
                    _expected_version=offered_state['version'],
                    _expected_valid_until=offered_state['valid_until'],
                    _expected_fact={
                        key: write_proof.get(key)
                        for key in (
                            'bot',
                            'group',
                            'generation',
                            'version',
                            'recovery_revision',
                            'writer_revision',
                        )
                    },
                )
            except ValueError as error:
                if str(error) == '授权状态已变化':
                    raise TargetStateChangedError from error
                raise
            log.info(f'[{bot}] 拉黑 group={group} member={member}')
            await plugin.reply(click, f'已拉黑 {who}：在 {where} 不能查询忍3账号')

        await confirmations.offer(event, f'确认拉黑 {who}？', label='拉黑', state=state, run=run, business_group=group if menu else None)

    async def allow(self, t):
        event, acl, member = t['event'], t['acl'], t['member']
        bot, group = event.appid, t.get('group', event.group_id)
        decision = await acl.evaluate(bot, service.CONSUMER, service.FUNCTION, group, member, action='invoke')
        local, broad = group_query_denial_scopes(decision.get('denies', []), group, member)
        broad_hint = '该成员仍受宽范围拉黑限制，请在后台「授权管理」处理'
        if not local:
            await self.plugin.reply(event, broad_hint if broad else f'{t["who"]}不在 {t["where"]} 的忍3拒绝名单中')
            return
        await acl.manage_access(
            bot,
            service.CONSUMER,
            'allow',
            function=service.FUNCTION,
            group=group,
            member=member,
            _expected_version=decision['version'],
        )
        log.info(f'[{bot}] 解除拉黑 group={group} member={member}')
        summary = f'已解除 {t["who"]}在 {t["where"]} 的忍3拉黑'
        await self.plugin.reply(event, f'{summary}；{broad_hint}' if broad else summary)

    async def explain(self, t):
        event, acl, member = t['event'], t['acl'], t['member']
        bot, group = event.appid, t.get('group', event.group_id)
        authority = await self.plugin.group_admin.query_authority(bot, group, member)
        decision = await self.plugin.query_decision(acl, bot, group, member, authority=authority)
        opened = await self.plugin.store.get(bot, 'groups', group)
        is_open = bool(opened and opened['enabled'])
        head = f'{t["who"]}在 {t["where"]}'
        if is_open and not self.plugin.emergency.current(bot, group):
            await self.plugin.reply(event, f'{head} 的忍3账号查询当前因紧急模式暂停')
            return
        if is_open and decision['allowed'] and decision['reason'] == 'verified_authority':
            directory = await self.plugin.queryable_directory(bot, group, member)
            if not acl.decision_current(bot, decision):
                await self.plugin.reply(event, f'{head} 的查密资格刚刚变化，请再问一次')
                return
            if directory:
                await self.plugin.reply(event, f'{head} 可以查询忍3账号：当前本群忍3管理员身份')
            else:
                await self.plugin.reply(event, f'{head} 拥有忍3管理员查密资格，当前没有可查询的账号')
            return
        if decision['allowed'] and is_open and decision['reason'] == 'explicit':
            sources = [
                '管理员授权' if source.get('granted_by') else '入群自动授权' if source.get('basis') == 'native_join' else '主人授权'
                for source in decision['sources'] if source['status'] == 'active' and source['invoke']
            ]
            basis = '、'.join(dict.fromkeys(sources))
            if decision.get('join_recovered'):
                basis += '（已通过主人确认恢复）'
            until = decision['valid_until']
            basis += '，长期有效' if until is None else '，有效至 ' + time.strftime('%Y-%m-%d %H:%M', time.localtime(until))
            await self.plugin.reply(event, f'{head} 可以查询忍3账号：{basis}')
            return
        reasons = [] if is_open else ['本群未开放忍3账号查询']
        if is_open and decision['allowed']:
            reasons.append(WHY['no_explicit_permission'])
        elif not decision['allowed'] and not (decision['reason'] == 'scope_disabled' and not is_open):
            reasons.append(
                '原有入群自动授权等待主人重新确认在群'
                if decision.get('join_recovery_pending') else WHY.get(decision['reason'], decision['reason'])
            )
        await self.plugin.reply(event, f'{head} 不能查询忍3账号：' + '；'.join(reasons))

    async def confirm(self, t):
        event, proof, facts = t['event'], t['proof'], t['facts']
        bot, group = event.appid, t.get('group', event.group_id)
        head = f'{t["who"]}在 {t["where"]}'
        row = proof['member'] or {}
        if proof.get('confirmed_join_cycle'):
            await self.plugin.reply(event, f'{head} 的在群事实已确认，无需重复')
            return
        evidence = f'主人在主人菜单选择“确认在群”（消息 {event.message_id or "未知"}）' if 'group' in t else (
            f'主人在本群发送“确认在群 @成员”（消息 {event.message_id or "未知"}）'
        )

        def owner_current():
            acl = self.plugin.access_provider()
            return bool(self.plugin.active and acl is t['acl'] and acl.active and acl.group_state() is facts and self.plugin.is_owner(event))

        if not owner_current():
            return
        result = await facts.confirm_member(
            bot, group, t['member'], evidence=evidence[:1000], expected_version=proof['version'],
            member_role=row.get('member_role') if proof['usable'] else None, join_recovery_allowed=owner_current,
        )
        if not owner_current():
            return
        if result.get('reason') or result.get('status') != 'present':
            await self.plugin.reply(event, '确认在群待处理：成员在群事实未能确认，请稍后重试')
            return
        log.info(f'[{bot}] 确认在群 group={group} member={t["member"]}')
        message = f'已确认 {head}'
        if not result.get('reliable'):
            message += '，请恢复群状态基线后再查询'
        await self.plugin.reply(event, message)


METHODS = {'授权': 'grant', '撤销': 'revoke', '拉黑': 'deny', '解除拉黑': 'allow', '为什么': 'explain', '确认在群': 'confirm'}
