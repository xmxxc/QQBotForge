"""Server-held owner sessions keep message channel separate from business group."""
import asyncio
import json
import re
import sqlite3
import time
from hashlib import sha256
from uuid import uuid4

from core.application import get_app
from core.base.config import cfg
from core.display import display_group, display_member, format_group
from core.plugin._blacklist import get_blacklist_map
from modules.group_state.storage import ExtensionStore

ROTATION_LABELS = {'cron_enabled': '定时改密', 'after_query_enabled': '查密后延时改密'}
ROTATION_TIPS = '请更新 QQ 后重试，或在后台管理'
GROUP_ROTATION_TIPS = '请更新 QQ 后重试'


class OwnerMenu:
    def __init__(self, ctx):
        self.ctx = ctx
        self.active = True
        self.clock = time.time
        self.store = ExtensionStore(ctx.get_data_path('owner-menu.db'))
        self.addresses = {}
        self.action_lock = asyncio.Lock()
        self.pushed = set()
        self.subscription = None
        self.tasks = set()
        # Reuse #143's one-shot, initiating-owner confirmation implementation.
        from plugins.ninja3.owner_commands import Confirmations
        self.confirmations = Confirmations(self, prefix='omc', menu=True)

    @staticmethod
    def is_owner(event):
        from plugins.ninja3.service import Ninja3
        return Ninja3.is_owner(event)

    @staticmethod
    def module(name):
        app = get_app()
        return app.module_manager.get(name) if app and app.module_manager else None

    @staticmethod
    def ninja(bot):
        import sys
        entry = sys.modules.get('plugins.ninja3')
        plugin = getattr(entry, '_instance', None)
        return plugin if plugin and plugin.active and plugin.plugin_available(bot) else None

    @staticmethod
    def sender(bot):
        app = get_app()
        instance = app.get_bot(bot) if app else None
        return instance.sender if instance else None

    def updater(self):
        from web.tools._updater.handlers import get_updater
        try:
            return get_updater()
        except RuntimeError:
            return None

    async def reply(self, event, content, *, gate=None, **kwargs):
        from plugins.ninja3.service import Ninja3
        if gate is not None:
            if not gate():
                return 'stale'
            kwargs['send_check'] = gate
        sender = self.sender(event.appid)
        if not sender:
            return 'unavailable'
        try:
            return Ninja3.outcome(await sender.reply(event, content, **kwargs))
        except Exception:  # transport outcome unknown; never retry sensitive cards
            return 'unknown'

    def valid(self, event, session):
        return (self.active and self.is_owner(event) and session.get('bot') == event.appid
                and session.get('owner') == event.raw_user_id and session.get('channel') == event.group_id
                and session.get('schema') == 1)

    async def card(self, bot, owner, channel, group, title, rows, *, stamp=None, tips=None):
        now = self.clock()
        token = uuid4().hex
        actions = []
        buttons = []
        for row in rows:
            line = []
            for label, action in row:
                actions.append(action)
                button = {'text': label[:40], 'type': 1, 'data': f'om:{token}:{len(actions)-1}'}
                if tips:
                    button['tips'] = tips
                # C2C uses the conversation default. The stored card binds the initiating owner.
                if channel:
                    button['list'] = [owner]
                line.append(button)
            buttons.append(line)
        session = dict(schema=1, bot=bot, owner=owner, channel=channel, group=group,
                       created=now, actions=actions, stamp=stamp)
        await self.store.put(bot, 'cards', token, session)
        return title, buttons, token, session

    async def show(self, event, group, title, rows, *, stamp=None, tips=None, send_check=None):
        content, buttons, token, session = await self.card(event.appid, event.raw_user_id, event.group_id, group, title, rows, stamp=stamp, tips=tips)
        result = await self.reply(
            event, content, buttons=buttons, send_check=lambda: self.valid(event, session) and (send_check is None or send_check()),
        )
        if result in {'failed', 'unavailable'}:
            await self.store.delete(event.appid, 'cards', token)
            await self.reply(event, '按钮暂不可用，请重新打开主人菜单或使用后台')

    async def on_event(self, event):
        if not self.active:
            return event
        content = (event.content or '').strip()
        command = content in {'主人菜单', '主人命令'} and event.event_type in {'GROUP_AT_MESSAGE_CREATE', 'GROUP_MESSAGE_CREATE', 'C2C_MESSAGE_CREATE'}
        callback = event.event_type == 'INTERACTION_CREATE' and content.startswith(('om:', 'omc:'))
        if not command and not callback:
            return event
        if callback:
            event.set_callback_code(0)
        if not self.is_owner(event):
            await self.reply(event, '仅主人可用')
            return None
        if event.is_channel:
            await self.reply(event, '请在群或私聊打开主人菜单')
            return None
        try:
            if event.event_type == 'C2C_MESSAGE_CREATE':
                self.addresses[(event.appid, event.raw_user_id)] = event.raw_user_id
                ninja = self.ninja(event.appid)
                if ninja:
                    await ninja.store.put(event.appid, 'owners', 'observed_c2c', {'private_id': event.raw_user_id, 'authenticated_id': event.raw_user_id, 'source': 'observed_owner_c2c'})
            if command:
                await self.open(event)
            else:
                raw = event.interaction_data or {}
                if raw.get('application_id', event.appid) != event.appid or raw.get('type') not in {11, 12} or raw.get('scene') != ('group' if event.group_id else 'c2c') or raw.get('chat_type') != (1 if event.group_id else 2):
                    await self.reply(event, '已失效，请重新打开主人菜单')
                else:
                    async with self.action_lock:
                        if not self.active:
                            return None
                        if not self.is_owner(event):
                            await self.reply(event, '仅主人可用')
                            return None
                        if content.startswith('omc:'):
                            await self.confirmation_click(event)
                        else:
                            await self.click(event)
        except (ValueError, RuntimeError, sqlite3.Error, OSError) as error:
            self.ctx.log.error(f'主人菜单未完成: {type(error).__name__}')
            await self.unavailable(event, '操作未完成：参数或状态已变化，或服务暂不可用')
        return None

    async def open(self, event):
        facts = self.module('group_state')
        if not facts:
            await self.unavailable(event, '群状态模块未启用')
            return
        snapshot = await facts.snapshot(event.appid)
        if not event.group_id:
            await self.groups(event, snapshot, 0)
        else:
            await self.home(event, event.group_id, snapshot)

    async def groups(self, event, snapshot, page):
        groups = snapshot['groups']
        if not groups and not event.group_id and self.ninja(event.appid):
            await self.show(event, '', '主人菜单', [[('忍3管理', ('ninja_bot',)), ('授权管理', ('access',))]])
            return
        page = min(max(page, 0), max(0, (len(groups)-1)//4))
        rows = [[(await display_group(event.appid, g['group']), ('home', g['group']))] for g in groups[page*4:page*4+4]]
        nav = []
        if page:
            nav.append(('上一页', ('groups', page-1)))
        if (page+1)*4 < len(groups):
            nav.append(('下一页', ('groups', page+1)))
        if not event.group_id and self.ninja(event.appid):
            nav.extend([('忍3管理', ('ninja_bot',)), ('授权管理', ('access',))])
        nav.append(('返回', ('groups', 0)))
        await self.show(event, '', '主人菜单 · 请选择群', rows+[nav])

    async def home(self, event, group, snapshot):
        rows = [[('忍3管理', ('ninja',)), ('授权管理', ('access',))], [('群状态', ('state',))]]
        if self.updater() is not None:
            rows[-1].append(('更新', ('updates',)))
        if not event.group_id:
            rows.append([('返回', ('groups', 0))])
        recovery = snapshot['recovery']
        state = '待恢复' if not recovery['ready'] or recovery['pause'] else '已就绪'
        await self.show(event, group, f'主人菜单 · {await display_group(event.appid, group)}\n群状态：{state}', rows)

    async def click(self, event):
        if event.content == 'om:open':
            await self.open(event)
            return
        match = re.fullmatch(r'om:([0-9a-f]{32}):([0-9]{1,2})', event.content or '')
        session = await self.store.get(event.appid, 'cards', match[1]) if match else None
        if not session or not self.valid(event, session) or int(match[2]) >= len(session['actions']):
            await self.unavailable(event, '卡片记录不可用或与当前主人、Bot、群不匹配')
            return
        action = session['actions'][int(match[2])]
        group = session['group']
        facts = self.module('group_state')
        if not facts:
            await self.unavailable(event, '群状态模块未启用')
            return
        snapshot = await facts.snapshot(event.appid)
        if not self.valid(event, session):
            await self.unavailable(event, '当前主人或菜单状态已变化')
            return
        if action[0] == 'groups':
            await self.groups(event, snapshot, action[1])
            return
        if action[0] == 'home':
            group = action[1] if len(action) > 1 else group
        if not group and action[0] == 'ninja_settings' and len(action) > 1 and isinstance(action[1], str):
            group = action[1]
        if not group and action[0] in {'admins', 'admin_switches'} and len(action) == 3:
            group, action = action[2], action[:2]
        if group and group not in {g['group'] for g in snapshot['groups']}:
            await self.unavailable(event, '卡片对应的群已不在当前群记录中')
            return
        if action[0] in {'rotation_account', 'rotation_set'}:
            await self.rotation_account(event, group, action, session)
            return
        if action[0] == 'list' and session['stamp'] and tuple(session['stamp'][1:]) != await self.stamp(event.appid, group):
            await self.reply(event, '名单状态已变化，已返回第一页')
            await self.listing(event, group, session['stamp'][0], 0)
            return
        if action[0] == 'member' and action[1] == '授权':
            if not session.get('stamp') or tuple(session['stamp'][1:3]) != (await self.stamp(event.appid, group))[:2]:
                await self.unavailable(event, '名单状态已变化，请重新选择成员')
                return
            # A repeated click may report an active grant, but never recreate a revoked one.
            action = (*action, tuple(session['stamp'][1:]))
        pending = set(self.confirmations.pending)
        from plugins.ninja3.owner_commands import TargetStateChangedError

        try:
            await self.dispatch(event, group, action, snapshot)
        except TargetStateChangedError:
            await self.unavailable(event, '目标状态已变化，请重新选择')
            return
        await self.remember_confirmations(event, group, action, pending)
        if action[0] in {'member', 'recover', 'rebuild', 'recover_all', 'check_update', 'update', 'update_progress', 'batch_confirm'} and not (set(self.confirmations.pending) - pending):
            await self.return_card(event, group)

    async def return_card(self, event, group):
        if self.active and self.is_owner(event):
            await self.show(event, group, '继续管理', [[('返回', ('home',) if group else ('groups', 0)), ('打开新菜单', ('open',))]])

    async def unavailable(self, event, reason, *, tips=None):
        button = {'text': '打开新菜单', 'type': 1, 'data': 'om:open'}
        if tips:
            button['tips'] = tips
        if event.group_id:
            button['list'] = [event.raw_user_id]
        await self.reply(event, reason, buttons=[[button]])

    async def remember_confirmations(self, event, group, action, before):
        for token in set(self.confirmations.pending) - before:
            request = self.confirmations.pending[token]
            replay_action = request.setdefault('menu_action', action)
            await self.store.put(event.appid, 'confirmations', token, dict(
                schema=1, bot=event.appid, owner=event.raw_user_id, channel=event.group_id,
                group=group, action=replay_action,
            ))

    async def confirmation_click(self, event):
        match = re.fullmatch(r'omc:(ok|no):([0-9a-f]{32})', event.content or '')
        if not match:
            await self.unavailable(event, '确认按钮参数无效')
            return
        choice, token = match.groups()
        request = self.confirmations.pending.get(token)
        if request and request['expires_at'] > self.clock():
            await self.confirmations.click(event, choice == 'ok', token)
            if token not in self.confirmations.pending:
                if request['after'] or request['on_cancel']:
                    return
                if request['label'] == '关闭本群':
                    await self.ninja_group_settings(event, request['business_group'], ('ninja_settings',), {},
                                                    picker_page=request['menu_action'][2] if len(request['menu_action']) > 2 else None,
                                                    back=request['menu_action'][3] if len(request['menu_action']) > 3 else ('ninja',))
                else:
                    await self.return_card(event, request.get('business_group') or '')
            return
        self.confirmations.pending.pop(token, None)
        saved = await self.store.get(event.appid, 'confirmations', token)
        if not saved or not self.valid(event, saved):
            await self.unavailable(event, '确认记录不可用或与当前主人、Bot、群不匹配')
            return
        if saved['action'][0] in {'emergency_review', 'emergency_exit', 'emergency_resume'}:
            await self.reply(event, '确认已失效，请按当前状态重新操作')
            await self.ninja_home(event, saved['group'], *saved['action'][2:])
            return
        if saved['action'][0] == 'password_select' and (event.group_id or choice == 'no'):
            await self.unavailable(event, '确认已失效，请重新选择账号')
            return
        if saved['action'][0] == 'select' or event.group_id and saved['action'][0] == 'batch_review':
            await self.unavailable(event, '确认已失效，请重新选择批次')
            return
        if choice == 'no':
            await self.reply(event, '已取消；历史按钮不会执行操作')
            await self.return_card(event, saved['group'])
            return
        # Durable records contain action IDs only. Fresh confirmation closures
        # always read today's target; no callable or old permission snapshot is persisted.
        facts = self.module('group_state')
        if not facts:
            await self.unavailable(event, '群状态模块未启用')
            return
        snapshot = await facts.snapshot(event.appid)
        if saved['group'] and saved['group'] not in {g['group'] for g in snapshot['groups']}:
            await self.unavailable(event, '确认对应的群已不在当前群记录中')
            return
        before = set(self.confirmations.pending)
        await self.dispatch(event, saved['group'], saved['action'], snapshot)
        await self.remember_confirmations(event, saved['group'], saved['action'], before)

    async def offer_revoke(self, event, group, member, ninja):
        from plugins.ninja3.owner_commands import TargetStateChangedError
        acl, facts, bot = self.module('access_control'), self.module('group_state'), event.appid

        if not acl or not facts:
            await self.unavailable(event, '授权或群状态模块未启用')
            return

        async def state():
            if (self.ninja(bot) is not ninja or self.module('access_control') is not acl
                    or self.module('group_state') is not facts or ninja.emergency.active(bot)):
                raise TargetStateChangedError
            return (await acl.access_snapshot(bot, 'ninja3'), await self.stamp(bot, group))

        async def run(click, offered):
            if await state() != offered or not self.active or not self.is_owner(click):
                raise TargetStateChangedError
            try:
                await acl.manage_access(bot, 'ninja3', 'revoke', function='query', group=group, member=member,
                                        _expected_version=offered[0]['version'])
            except ValueError as error:
                if str(error) == '授权状态已变化':
                    raise TargetStateChangedError from error
                raise
            message = f'已撤销 {await display_member(bot, member)}在 {await display_group(bot, group)} 的忍3查询授权'
            if await ninja.group_admin.identity(bot, group, member) is not None:
                message += '\n对方仍是本群管理员，可以用管理员身份查密。'
            await self.reply(click, message)

        await self.confirmations.offer(
            event, f'确认撤销 {await display_member(bot, member)}在 {await display_group(bot, group)} 的当前忍3查询授权？',
            label='撤销', state=state, run=run, business_group=group,
        )

    async def dispatch(self, event, group, action, snapshot):
        kind, bot = action[0], event.appid
        back = [('返回', ('home',))]
        if kind == 'open':
            await self.open(event)
        elif kind == 'home':
            await self.home(event, group, snapshot)
        elif kind == 'state':
            from modules.group_state.text import REASONS, group_line, recovery_line
            recovery = snapshot['recovery']
            row = next(g for g in snapshot['groups'] if g['group'] == group)
            reason = recovery['pause'] or row.get('reason', '')
            title = f'{await display_group(bot, group)}\n' + ('待恢复：' + REASONS.get(reason, reason) if not recovery['ready'] or recovery['pause'] else '已就绪')
            names = {'groups': {group: await display_group(bot, group)}}
            title += '\n' + recovery_line(recovery, recovery['pause']) + '\n' + group_line(row, names)
            scope, stamp = self.recovery_scope(snapshot)
            title += '\n' + scope
            recover = ('recover', stamp)
            await self.show(event, group, title, [[('本群状态', ('state',)), ('刷新', ('refresh',))], [('恢复基线', ('rebuild',))], [('全部确认在群并恢复', recover)], [back[0]]])
        elif kind == 'refresh':
            await self.module('group_state').refresh(bot, group)
            await self.dispatch(event, group, ('state',), await self.module('group_state').snapshot(bot))
        elif kind in {'rebuild', 'recover', 'recover_all'}:
            # The baseline is Bot-wide and re-verifies every group, so a group card's
            # 'recover' confirms every known group like the startup card's 'recover_all'.
            if kind != 'rebuild' and tuple(action[1:]) != (self.recovery_scope(snapshot)[1],):
                await self.reply(event, '已记录成员范围变化，请重新打开群状态确认范围')
                return
            await self.recover(event, group, confirm=kind != 'rebuild', snapshot=snapshot)
        elif kind == 'access':
            rows = [
                [('成员列表', ('list', 'members', 0)), ('授权列表', ('list', 'grants', 0))],
                [('拉黑列表', ('list', 'denies', 0)), ('未授权查询通知', ('list', 'notices', 0))],
            ]
            if self.ninja(bot):
                admin_list, admin_settings = ('admins', 0), ('admin_switches',)
                if not group:
                    admin_list = ('access_group', 'admins', 0)
                    admin_settings = ('access_group', 'admin_switches', 0)
                rows.append([('管理员列表', admin_list), ('管理员权限', admin_settings)])
            await self.show(event, group, '授权管理', rows + [back])
        elif kind in {'admins', 'admin_add', 'admin_role', 'admin_switches', 'admin_switch'}:
            await self.group_admins(event, group, action)
        elif kind == 'list':
            await self.listing(event, group, action[1], action[2])
        elif kind == 'member':
            ninja = self.ninja(bot)
            if not ninja:
                await self.unavailable(event, '忍3功能未启用')
            elif action[1] == '撤销':
                await self.offer_revoke(event, group, action[2], ninja)
            else:
                await ninja.owner_commands.execute(
                    event, action[1], group, action[2], confirmations=self.confirmations,
                    grant_stamp=action[3] if action[1] == '授权' else None,
                )
        elif kind == 'shortcut':
            await self.require_ninja(bot).menu(event)
        elif kind in {'ninja', 'ninja_bot'}:
            await self.ninja_home(event, group if kind == 'ninja' else '', *action[1:])
        elif kind in {'ninja_settings', 'access_group'}:
            picker_page = action[2] if kind == 'ninja_settings' and len(action) >= 3 else None
            back = action[3] if kind == 'ninja_settings' and len(action) == 4 else ('ninja',)
            await self.ninja_group_settings(event, group, action, snapshot, picker_page=picker_page, back=back)
        elif kind == 'ninja_settings_picker':
            await self.ninja_group_settings(event, '', ('ninja_settings', action[1]), snapshot,
                                            back=action[2] if len(action) > 2 else ('ninja',))
        elif kind == 'password_select':
            await self.offer_password_change(event, group, *action[1:])
        elif kind == 'account_details':
            await self.open_account_details(event, group, *action[1:])
        elif kind == 'sync_password':
            ninja = self.require_ninja(bot)
            home = action[1] if len(action) > 1 else ('ninja',)
            await ninja.password_sync.open(event, back=self.ninja_return(ninja, group, home))
        elif kind in {'emergency_review', 'emergency_exit', 'emergency_resume'}:
            await self.offer_emergency_change(event, group, kind, action[1] if len(action) > 1 else None, *action[2:])
        elif kind == 'emergency_scope':
            await self.ninja_shortcut(event, action[1], None)
        elif kind == 'emergency_results':
            await self.emergency_results(event, group, *action[1:])
        elif kind == 'password_results':
            await self.password_results(event, group, *action[1:])
        elif kind == 'enable':
            ninja = self.require_ninja(bot)
            if not group:
                await self.ninja_group_settings(event, group, ('ninja_settings',), snapshot)
                return
            if not action[1]:
                await self.offer_close(event, group, ninja)
            else:
                await ninja.manage_group(bot, 'save', {'group': group, 'enabled': True})
                await self.ninja_group_settings(event, group, ('ninja_settings',), snapshot,
                                                picker_page=action[2] if len(action) > 2 else None,
                                                back=action[3] if len(action) > 3 else ('ninja',))
        elif kind in {'accounts', 'select_accounts', 'batches', 'rotation_accounts', 'password_accounts'}:
            await self.ninja_list(event, group, kind, *action[1:])
        elif kind == 'select':
            ninja = self.require_ninja(bot)
            version = action[2] if len(action) > 2 else None
            targets = version if action[1] is None and event.group_id else (
                [version if event.group_id else (action[1], version)] if action[1] is not None else [])
            if event.group_id and (not targets or any(not isinstance(target, (tuple, list)) or len(target) != 4 for target in targets)):
                await self.unavailable(event, '账号范围已变化，请重新选择')
                return
            ids = [target[0] for target in targets] if targets else None
            batch = await ninja.password_batches.select(
                bot, event.raw_user_id, ids, guard=self.account_guard(event, ninja, targets))
            await self.review_batch(event, group, ninja, batch['id'], event.raw_user_id, targets)
        elif kind == 'batch_review':
            await self.review_batch(event, group, self.require_ninja(bot), action[1], action[2], action[3] if len(action) > 3 else ())
        elif kind == 'batch_confirm':
            await self.confirm_batch(event, self.require_ninja(bot), action[1], action[2])
        elif kind in {'batch_get', 'batch_cancel'}:
            ninja = self.require_ninja(bot)
            revision = ninja.revision(bot)
            existing = await ninja.password_batches.get(bot, action[1])
            guard = None
            if event.group_id:
                visible = {item['id']: item['target'] for item in await self.group_accounts(ninja, event)}
                if not existing['items'] or any(item['account'] not in visible for item in existing['items']):
                    await self.unavailable(event, '批次已不在本群范围')
                    return
                guard = self.account_guard(event, ninja, [visible[item['account']] for item in existing['items']])
            batch = await ninja.password_batches.cancel(bot, action[1], guard=guard) if kind == 'batch_cancel' else existing
            parent = action[2] if len(action) > 2 else ('batches', 0)
            await self.show(event, group, ninja.batch_summary(batch, detailed=not bool(event.group_id)) + '\n取消只停止未开始项', [
                [('刷新进度', ('batch_get', action[1], parent)), ('取消未开始项', ('batch_cancel', action[1], parent))],
                [('返回', parent)],
            ], send_check=(lambda: self.group_delivery(event, ninja, revision)) if event.group_id else None)
        elif kind == 'updates':
            await self.show(event, group, '更新（沿用更新器 CI、锁、备份与重启门禁）', [[('检查更新', ('check_update',)), ('更新到最新', ('update',)), ('更新进度', ('update_progress',))], back])
        elif kind in {'check_update', 'update', 'update_progress'}:
            updater = self.updater()
            if not updater:
                await self.unavailable(event, '更新功能当前不可用')
                return
            if kind == 'update_progress':
                result = updater.get_progress()
                await self.reply(event, f'更新进度 {result.get("progress", 0)}%：{result.get("message", "未知")}')
            elif kind == 'check_update':
                result = await updater.check_for_updates()
                await self.reply(event, result.get('error') or ('有可用更新' if result.get('has_update') else '当前已是最新版本'))
            else:
                await self.reply(event, '更新已提交给现有更新器，请在后台查看进度')
                self.start(self.update(updater, event))
        else:
            await self.unavailable(event, '卡片功能已下线或参数版本不再支持')

    async def group_admins(self, event, group, action):
        from plugins.ninja3.group_admin import PERMISSIONS
        from plugins.ninja3.owner_commands import TargetStateChangedError
        from plugins.ninja3.service import BusinessError

        bot = event.appid
        admins = self.require_ninja(bot).group_admin
        kind = action[0]
        where = await display_group(bot, group)
        back = [('返回', ('access',))]
        if kind == 'admin_role':
            _, member, granting, version, generation, candidate_fact = action
            try:
                await admins.offer_role(
                    event, group, member, granting, version=version, generation=generation,
                    candidate_fact=tuple(candidate_fact) if candidate_fact is not None else None,
                )
            except TargetStateChangedError:
                await self.reply(event, '管理员名单已变化，请重新选择成员')
            except BusinessError as error:
                await self.reply(event, str(error))
            return
        lines = []
        if kind == 'admin_switch' and not await admins.set_switch(event, group, *action[1:]):
            lines.append('设置状态已变化，请按本页状态操作')
        if kind in {'admin_switches', 'admin_switch'}:
            switches, _ = await admins.settings(event, group)
            lines += [f'{where} · 管理员权限', '对本群所有管理员立即生效']
            buttons = {}
            for permission, label in PERMISSIONS.items():
                enabled, version = switches[permission]
                lines.append(f'{label}：{"开启" if enabled else "关闭"}')
                buttons[permission] = (('关闭' if enabled else '开启') + label, ('admin_switch', permission, not enabled, version, admins.generation))
            lines.append('本群紧急模式可尝试修改本群全部符合条件的账号，独立于单账号和批量改密开关。')
            rows = [[buttons['single'], buttons['batch']], [buttons['sync'], buttons['emergency']], [buttons['member_query']]]
            await self.show(event, group, '\n'.join(lines), rows + [back])
            return

        granting = kind == 'admin_add'
        try:
            entries, current = await admins.role_list(event, group, granting=granting)
        except TargetStateChangedError:
            await self.unavailable(event, '管理员名单已变化，请重新打开')
            return
        except BusinessError as error:
            await self.unavailable(event, str(error))
            return
        count = len(entries)
        page = min(max(0, action[1]), max(0, (count - 1) // 4))
        rows = [
            [(('授权 ' if granting else '撤销 ') + await display_member(bot, member),
              ('admin_role', member, granting, version, admins.generation, fact))]
            for member, version, fact in entries[page * 4:(page + 1) * 4]
        ]
        nav = []
        if page:
            nav.append(('上一页', (kind, page - 1)))
        if (page + 1) * 4 < count:
            nav.append(('下一页', (kind, page + 1)))
        # QQ allows five rows. Keep the fifth for all controls on a full page.
        if granting:
            nav.append(('返回', ('admins', 0)))
        else:
            nav.extend([('授权管理员', ('admin_add', 0)), *back])
        rows.append(nav)
        title = f'{where} · ' + ('选择授权成员' if granting else '管理员列表')
        if not entries:
            title += '\n当前没有可选成员' if granting else '\n本群暂无管理员'
        if event.group_id:
            await self.deliver_list(event, group, title, rows, count, send_check=current)
        else:
            await self.show(event, group, title, rows, send_check=current)

    def require_ninja(self, bot):
        ninja = self.ninja(bot)
        if ninja is None:
            raise RuntimeError('忍3未启用')
        return ninja

    async def ninja_shortcut(self, event, command, alias):
        bot, group = event.appid, event.group_id
        if not self.active or not self.is_owner(event):
            return
        ninja = self.require_ninja(bot)
        home = ('ninja', ('shortcut',))
        if command == '账号详情':
            await ninja.account_details.open(event, alias=alias, back=self.ninja_return(ninja, group, home))
        elif command in {'授权管理', '群状态'} and alias is None:
            facts = self.module('group_state')
            snapshot = await facts.snapshot(bot) if facts else None
            if not snapshot or not any(row['group'] == group for row in snapshot['groups']):
                await self.unavailable(event, '本群状态暂不可用，请稍后重试')
                return
            await self.dispatch(event, group, ('access' if command == '授权管理' else 'state',), snapshot)
        elif command in {'紧急模式', '本群紧急模式', '全局紧急模式'}:
            if command == '紧急模式' and alias is None:
                await self.show(event, group, '请选择紧急模式范围', [[
                    ('本群紧急模式', ('emergency_scope', '本群紧急模式')),
                    ('全局紧急模式', ('emergency_scope', '全局紧急模式')),
                ], [('返回', ('shortcut',))]])
                return
            scope = {'本群': '本群紧急模式', '全局': '全局紧急模式'}.get(alias) if command == '紧急模式' else command
            if scope == '本群紧急模式':
                state = await ninja.emergency.status(bot, group=group)
                action = 'exit' if state['state'] in {'active', 'starting'} else 'enter'
                await ninja.group_emergency_action(event, action, expected=ninja.emergency.transition_state(state), after=ninja.menu)
            elif scope == '全局紧急模式':
                try:
                    state = await ninja.emergency.confirmed_status(bot)
                except (ValueError, RuntimeError, sqlite3.Error, OSError):
                    await self.ninja_home(event, group, ('shortcut',))
                    return
                kind = 'emergency_exit' if state['state'] in {'active', 'starting'} else 'emergency_review'
                await self.offer_emergency_change(event, group, kind, ninja.emergency.transition_state(state), ('shortcut',))
        elif command == '同步密码':
            await ninja.password_sync.open(event, name=alias, back=self.ninja_return(ninja, group, home))
        elif command in {'改密', '单账号改密', '自动改密', '改密记录'}:
            kind = 'rotation_accounts' if command == '自动改密' else 'password_accounts'
            parent = (kind, 0, home)
            if alias is None:
                await self.dispatch(event, group, ('password_results', None, home) if command == '改密记录' else parent, {})
                return
            target = next((item for item in await self.group_accounts(ninja, event) if item['name'] == alias), None)
            if target is None:
                await self.reply(event, '本群没有可管理的匹配账号')
            elif command == '改密记录':
                await self.password_results(event, group, target['id'], home)
            elif command == '自动改密':
                session = dict(schema=1, bot=bot, owner=event.raw_user_id, channel=group)
                await self.rotation_account(event, group, ('rotation_account', target['id'], parent, target['target']), session)
            else:
                await self.offer_password_change(event, group, target['id'], target['target'], parent)

    def ninja_return(self, ninja, group, home):
        async def back(click):
            if self.active and self.is_owner(click) and self.ninja(click.appid) is ninja:
                await self.dispatch(click, group, home, {})

        return back

    async def open_account_details(self, event, group, home=('ninja',)):
        ninja = self.require_ninja(event.appid)
        await ninja.account_details.open(event, back=self.ninja_return(ninja, group, home))

    async def ninja_home(self, event, group, back=None):
        ninja = self.ninja(event.appid)
        if not ninja:
            await self.unavailable(event, '忍3功能未启用')
            return
        home = ('ninja', back) if back else ('ninja',)
        try:
            record = await ninja.emergency.confirmed_status(event.appid)
        except (ValueError, RuntimeError, sqlite3.Error, OSError):
            await self.show(event, group, '紧急模式状态暂不可读，请重试', [[('重试', home)]])
            return
        active = record['state'] in {'active', 'starting'}
        title = '忍3管理' + ('\n全局紧急模式已开启，所有群都已暂停查密。' if active else '')
        if active and record['phase'] == 'interrupted':
            title += '\n处理已中断，可到改密记录继续'
        transition = ninja.emergency.transition_state(record)
        toggle = ('退出全局紧急模式', ('emergency_exit', transition, back)) if active else (
            '开启全局紧急模式', ('emergency_review', transition, back))
        await self.show(event, group, title, [
            [('单账号改密', ('password_accounts', 0, home)), ('批量改密', ('select_accounts', 0, home))],
            [('自动改密', ('rotation_accounts', 0, home)), ('同步密码', ('sync_password', home))],
            [('账号详情', ('account_details', home)), ('改密记录', ('password_results', None, home))],
            [toggle],
            [('群设置', ('ninja_settings', None, None, home)), ('返回', back or (('home',) if group else ('groups', 0)))],
        ])

    async def ninja_group_settings(self, event, group, action, snapshot, *, picker_page=None, back=('ninja',)):
        ninja = self.require_ninja(event.appid)
        kind = action[0]
        if not group:
            page = (action[1] or 0) if kind == 'ninja_settings' and len(action) > 1 else (action[-1] if kind == 'access_group' else 0)
            groups = snapshot['groups']
            page = min(max(0, page), max(0, (len(groups) - 1) // 4))
            rows = []
            for row in groups[page * 4:page * 4 + 4]:
                key = row['group']
                target = ('ninja_settings', key, page, back) if kind == 'ninja_settings' else (action[1], 0, key)
                rows.append([(await display_group(event.appid, key), target)])
            nav = []
            if page:
                nav.append(('上一页', ('ninja_settings_picker', page - 1, back) if kind == 'ninja_settings' else (*action[:-1], page - 1)))
            if (page + 1) * 4 < len(groups):
                nav.append(('下一页', ('ninja_settings_picker', page + 1, back) if kind == 'ninja_settings' else (*action[:-1], page + 1)))
            nav.append(('返回', back if kind == 'ninja_settings' else ('access',)))
            await self.show(event, '', '请选择群' if groups else '当前没有可选群', rows + [nav])
            return
        bot = event.appid
        target = await display_group(bot, group)
        opened = await ninja.store.get(bot, 'groups', group)
        state = await ninja.emergency.status(bot, group=group)
        active = state['state'] in {'active', 'starting'}
        title = f'{target} · 群设置\n本群查询：{"开放" if opened and opened["enabled"] else "关闭"}'
        title += f'\n本群紧急模式 · {"已开启" if active else "已关闭"}'
        return_action = back if picker_page is None else ('ninja_settings_picker', picker_page, back)
        await self.show(event, group, title, [
            [('开放本群', ('enable', True, picker_page, back)), ('关闭本群', ('enable', False, picker_page, back))],
            [('返回', return_action)],
        ])

    async def group_accounts(self, ninja, event):
        from plugins.ninja3.account_details import FIELDS

        bot, group = event.appid, event.group_id

        def read(conn):
            scope = ninja.account_details.scope(conn, event)
            if scope is None:
                return []
            projection = ninja.store._projection(FIELDS)
            rows = conn.execute(
                f"SELECT {projection} FROM extension_records WHERE bot=? AND collection='accounts' ORDER BY rowid", (bot,))
            accounts = [json.loads(raw) for (raw,) in rows]
            return [dict(item, target=(item['id'], item['identity_version'], item['scope_version'], scope))
                    for item in accounts if item['enabled'] and group in item['open_groups']]

        return await ninja.store.atomic(read)

    def account_guard(self, event, ninja, targets):
        from plugins.ninja3.owner_commands import TargetStateChangedError

        def guard(connection):
            if not self.active or self.ninja(event.appid) is not ninja or not self.is_owner(event):
                raise TargetStateChangedError
            scope = ninja.account_details.scope(connection, event) if event.group_id else ()
            if scope is None:
                raise TargetStateChangedError
            for target in targets:
                account, version = target[:2]
                row = ninja.store._account_row(connection, event.appid, account,
                                               fields=('identity_version', 'scope_version', 'enabled', 'open_groups'))
                if not row:
                    raise TargetStateChangedError
                current = json.loads(row)
                if version != current['identity_version']:
                    raise TargetStateChangedError
                if event.group_id and (len(target) != 4 or current['scope_version'] != target[2]
                                       or tuple(target[3]) != scope or not current['enabled']
                                       or event.group_id not in current['open_groups']):
                    raise TargetStateChangedError
        return guard

    def group_delivery(self, event, ninja, revision):
        return (self.active and self.ninja(event.appid) is ninja and ninja.account_details.allowed(event)
                and (event.appid, event.group_id) not in ninja.departed_groups
                and ninja.unchanged(event.appid, revision))

    async def offer_password_change(self, event, group, account, version=None, back=('password_accounts', 0)):
        from plugins.ninja3.account_details import password_impact
        from plugins.ninja3.owner_commands import TargetStateChangedError
        from plugins.ninja3.password_tasks import TaskError
        from plugins.ninja3.service import PASSWORD_UNAVAILABLE

        bot = event.appid
        ninja = self.require_ninja(bot)
        if not ninja.password_change_ready(bot):
            await self.unavailable(event, '改密暂不可用，请稍后重试' if event.group_id else PASSWORD_UNAVAILABLE)
            return
        tasks = ninja.password_tasks
        actor = 'qq:' + event.user_id
        targets = [version if event.group_id and isinstance(version, (list, tuple)) else (account, version)]
        revision = ninja.revision(bot)
        guard = self.account_guard(event, ninja, targets)

        def snapshot(conn):
            guard(conn)
            if not ninja.account_details.allowed(event):
                raise TargetStateChangedError
            row = ninja.store._account_row(conn, bot, account, fields=('open_groups', 'scope_version'))
            data = json.loads(row)
            return data['scope_version'], tuple(data['open_groups'])

        def unchanged(conn):
            if snapshot(conn) != scope:
                raise TargetStateChangedError

        def deliverable():
            return not event.group_id or self.group_delivery(event, ninja, revision)

        async def refresh(click):
            await self.dispatch(click, group, back, {})

        try:
            scope = await ninja.store.atomic(snapshot)
            task = await tasks.select(bot, account, actor, guard=unchanged)
        except TargetStateChangedError:
            await self.unavailable(event, '账号范围已变化，请重新选择')
            return
        if task['state'] != 'selected':
            await self.reply(event, '已有改密请求，请查看改密记录。' if event.group_id else ninja.password_summary(task),
                             gate=deliverable)
            return

        async def state():
            await ninja.store.atomic(unchanged)
            current = await tasks.get(bot, task['id'])
            return current['id'] if current['state'] == 'selected' else None

        async def changed(click, **_kwargs):
            await self.reply(click, '账号范围或改密状态已变化，请重新选择')
            await refresh(click)

        async def cancel():
            def selection_guard(current):
                if (current['state'] != 'selected' or current['active'] or current['actor'] != actor
                        or current['account'] != account or current.get('admin_group') is not None
                        or not self.active or self.ninja(bot) is not ninja or not ninja.account_details.allowed(event)):
                    raise TargetStateChangedError

            await tasks.cancel(bot, task['id'], selection_guard=selection_guard)

        async def run(click, offered):
            def start_guard(conn, _submitting):
                try:
                    unchanged(conn)
                except TargetStateChangedError:
                    return False
                return True

            try:
                result = await tasks.confirm(bot, offered, actor, guard=unchanged,
                                             start_guard=start_guard if click.group_id else None,
                                             guard_account_scope=bool(click.group_id))
            except TaskError as error:
                await self.reply(click, '改密暂未完成，请查看改密记录' if click.group_id else str(error))
                return
            if result['state'] == 'cancelled':
                raise TargetStateChangedError
            await self.reply(click, '改密请求已记录，请查看改密记录。' if click.group_id else ninja.password_summary(result))

        impact = password_impact(scope[1])
        await self.confirmations.offer(
            event, f'单账号改密 · 为 {format_group(account, task["account_name"])} 换一个随机密码？{impact}',
            label='单账号改密', confirm_label='确认', state=state, expected_snapshot=task['id'], run=run,
            business_group=group, fallback='可到后台「忍者必须死3」操作', delivery_gate=deliverable,
            after=refresh, on_changed=changed, before_cancel=cancel,
        )

    async def offer_emergency_change(self, event, group, kind, transition, back=None):
        from plugins.ninja3.emergency import EmergencyError
        from plugins.ninja3.group_admin import blocked
        from plugins.ninja3.owner_commands import TargetStateChangedError

        bot = event.appid
        ninja = self.require_ninja(bot)
        exiting = kind == 'emergency_exit'
        resuming = kind == 'emergency_resume'

        def allowed(click):
            return (self.active and self.is_owner(click) and self.ninja(bot) is ninja
                    and not blocked(bot, click.group_id, click.raw_user_id)
                    and (bot, group) not in ninja.departed_groups)

        async def state():
            if not allowed(event):
                raise TargetStateChangedError
            if group:
                facts = self.module('group_state')
                if not facts or group not in {row['group'] for row in (await facts.snapshot(bot))['groups']}:
                    raise TargetStateChangedError
            if exiting:
                return await ninja.emergency.review_exit(bot)
            return await ninja.emergency.review_entry(bot)

        async def refresh(click):
            if allowed(click):
                await self.ninja_home(click, group, back)

        async def changed(click, **_kwargs):
            if allowed(click):
                await self.reply(click, '紧急模式状态已变化，请按更新后的菜单操作')
                await refresh(click)

        try:
            await ninja.emergency.confirmed_status(bot)
            initial = await state()
        except (EmergencyError, sqlite3.Error, OSError, RuntimeError):
            await refresh(event)
            return
        (_, mode, phase), accounts = initial
        active = mode in {'active', 'starting'}
        if (transition is None or tuple(transition) != initial[0]
                or (exiting and not active) or (resuming and (not active or phase != 'interrupted'))
                or (not exiting and not resuming and active)):
            await changed(event)
            return
        if exiting and accounts is not None:
            home = ('ninja', back)
            await self.show(event, group, f'本次紧急改密仍在进行或核验，暂时无法退出。\n{accounts}', [
                [('改密记录', ('password_results', None, home)), ('返回', home)],
            ], send_check=lambda: allowed(event))
            return
        if exiting:
            prompt = '确认退出全局紧急模式？未解决改密的账号仍暂停，其他账号可恢复查询。'
            label = '退出'
        elif resuming:
            prompt = f'将继续处理当前机器人剩余的 {len(accounts)} 个忍3账号，成员查询仍暂停。'
            label = '继续'
        else:
            prompt = f'将暂停成员查询，并处理当前机器人的全部 {len(accounts)} 个忍3账号。'
            label = '开启'
        if not exiting and not ninja.password_change_ready(bot):
            prompt += '\n改密暂不可用，成员查询仍会暂停。'

        async def run(click, offered):
            try:
                message = await ninja._change_global_emergency(exiting, bot, offered[0], offered[1], lambda: allowed(click))
            except EmergencyError as error:
                await self.reply(click, str(error))
            else:
                if not click.group_id:
                    await self.reply(click, message)

        await self.confirmations.offer(
            event, prompt, label=label + '全局紧急改密', confirm_label='确认' + label,
            state=state, expected_snapshot=initial, run=run, business_group=group, allowed=allowed,
            emergency_action=True, fallback='请更新 QQ 后重试', after=refresh, on_changed=changed,
        )

    async def password_results(self, event, group, account=None, home=('ninja',)):
        bot = event.appid
        ninja = self.require_ninja(bot)
        revision = ninja.revision(bot)
        grouped = bool(event.group_id)
        emergency = await ninja.emergency.status(bot)
        emergency_tasks = {item.get('task') for item in emergency['accounts']}
        directory = (await self.group_accounts(ninja, event) if grouped else
                     await ninja.store.project(bot, 'accounts', ('id', 'name')))
        names = {item['id']: item['name'] for item in directory}
        if account and account not in names:
            await self.reply(event, '账号范围已变化，请重新选择')
            return
        tasks = [task for task in await ninja.password_tasks.list(bot)
                 if task['id'] not in emergency_tasks and (not grouped or task['account'] in names)
                 and (not account or task['account'] == account)][-3:]
        emergency_items = [item for item in emergency['accounts']
                           if (not grouped or item['account'] in names) and (not account or item['account'] == account)]
        lines = ['改密记录 · 最近结果']
        buttons = []
        if emergency['state'] in {'active', 'starting'}:
            lines.append('紧急模式已开启，成员查询暂停。')
            transition = ninja.emergency.transition_state(emergency)
            back = home[1] if len(home) > 1 else None
            buttons.append([('退出全局紧急模式', ('emergency_exit', transition, back))])
            if emergency['phase'] == 'interrupted':
                buttons.append([('继续改密', ('emergency_resume', transition, back))])
        if emergency_items:
            lines.append(f'紧急换密码记录：{len(emergency_items)} 个账号。')
            buttons.append([('逐个查看', ('emergency_results', 0, account, home))])
        for task in reversed(tasks):
            name = names.get(task['account'])
            label = format_group(task['account'], name) + ' · ' if name else ''
            if task['state'] == 'selected':
                lines.append(label + '没有改（尚未提交）。请重新选择单账号改密并确认。')
            elif task['state'] == 'cancelled':
                lines.append(label + '已取消，未提交改密。')
            else:
                summary = ('改密成功' if task['local'] == 'committed' else '改密尚未完成') if grouped else ninja.password_summary(task).split('。', 1)[0]
                lines.append(label + summary)
        if not tasks:
            lines.append('还没有单账号改密结果。')
        if not grouped:
            lines.append('请到后台「忍者必须死3」查看详情和下一步。')
        nav = [('返回', home)]
        if not account:
            nav.insert(0, ('批量进度与取消', ('batches', 0, ('password_results', None, home))))
        await self.show(event, group, '\n'.join(lines), buttons + [nav],
                        send_check=(lambda: self.group_delivery(event, ninja, revision)) if grouped else None)

    async def emergency_results(self, event, group, page, account=None, home=('ninja',)):
        ninja = self.require_ninja(event.appid)
        revision = ninja.revision(event.appid)
        record = await ninja.emergency.status(event.appid)
        names = {item['id']: item['name'] for item in await self.group_accounts(ninja, event)} if event.group_id else None
        items = [item for item in record['accounts']
                 if (names is None or item['account'] in names) and (not account or item['account'] == account)]
        page = min(max(page, 0), max(0, (len(items) - 1) // 4))
        lines = ['紧急改密 · 逐个查看']
        for item in items[page * 4:(page + 1) * 4]:
            name = names[item['account']] if names is not None else item['name']
            label = ('改密成功' if item.get('current_status', item['status']) == 'success' else '改密尚未完成') if event.group_id else ninja.emergency_item_label(item, record['phase'])
            lines.append(f'{format_group(item["account"], name)} · {label}')
        if not event.group_id:
            lines.append('需要确认的账号请到后台查看详情，结果确定前先别再换密码。')
        nav = []
        if page:
            nav.append(('上一页', ('emergency_results', page - 1, account, home)))
        if (page + 1) * 4 < len(items):
            nav.append(('下一页', ('emergency_results', page + 1, account, home)))
        nav.append(('返回', ('password_results', account, home)))
        await self.show(event, group, '\n'.join(lines), [nav],
                        send_check=(lambda: self.group_delivery(event, ninja, revision)) if event.group_id else None)

    async def offer_close(self, event, group, ninja):
        from plugins.ninja3.owner_commands import TargetStateChangedError
        bot = event.appid

        async def state():
            if self.ninja(bot) is not ninja:
                raise TargetStateChangedError
            current = await ninja.store.get(bot, 'groups', group)
            if current is None:
                raise TargetStateChangedError
            return current

        async def run(click, offered):
            if await state() != offered or not self.active or not self.is_owner(click):
                raise TargetStateChangedError
            await ninja.manage_group(bot, 'save', {'group': group, 'enabled': False})
            await self.reply(click, '已关闭本群')

        current = await ninja.store.get(bot, 'groups', group)
        if not current:
            await self.unavailable(event, '此群已不在当前忍3开放群记录中')
            return
        await self.confirmations.offer(
            event, f'确认关闭 {await display_group(bot, group)} 的忍3查询入口？',
            label='关闭本群', state=state, run=run, business_group=group,
        )

    async def confirm_batch(self, event, ninja, key, actor, targets=()):
        from plugins.ninja3.owner_commands import TargetStateChangedError
        from plugins.ninja3.password_tasks import AccountChangedError, GuardRefusedError

        revision = ninja.revision(event.appid)
        if actor != event.raw_user_id or not self.is_owner(event) or self.ninja(event.appid) is not ninja:
            await self.unavailable(event, '批次记录与当前主人或忍3服务不匹配')
            return
        if event.group_id and (not targets or any(not isinstance(target, (tuple, list)) or len(target) != 4 for target in targets)):
            await self.unavailable(event, '批次范围已变化，请重新选择')
            return
        try:
            guard = self.account_guard(event, ninja, targets)

            by_account = {target[0]: target for target in targets}

            def account_guard(conn, account):
                try:
                    self.account_guard(event, ninja, [by_account[account]])(conn)
                except TargetStateChangedError as error:
                    raise GuardRefusedError('本群批次账号范围已变化') from error

            batch = await ninja.password_batches.confirm(
                event.appid, key, actor, guard=guard, account_guard=account_guard if event.group_id else None)
        except AccountChangedError as error:
            raise TargetStateChangedError from error
        await self.reply(event, ninja.batch_summary(batch, detailed=not bool(event.group_id)),
                         gate=(lambda: self.group_delivery(event, ninja, revision)) if event.group_id else None)

    async def review_batch(self, event, group, ninja, key, actor, targets=()):
        from plugins.ninja3.owner_commands import TargetStateChangedError
        bot = event.appid
        revision = ninja.revision(bot)
        batch = await ninja.password_batches.get(bot, key)
        if actor != event.raw_user_id:
            await self.unavailable(event, '请由选择账号的当前主人操作此批次')
            return
        if event.group_id and {target[0] for target in targets} != {item['account'] for item in batch['items']}:
            await self.unavailable(event, '批次范围已变化，请重新选择')
            return
        guard = self.account_guard(event, ninja, targets)
        if event.group_id:
            await ninja.store.atomic(guard)

        def deliverable():
            return not event.group_id or self.group_delivery(event, ninja, revision)

        if batch['state'] != 'selected':
            await self.reply(event, ninja.batch_summary(batch, detailed=not bool(event.group_id)), gate=deliverable)
            return

        async def state():
            if self.ninja(bot) is not ninja:
                raise TargetStateChangedError
            await ninja.store.atomic(guard)
            return await ninja.password_batches.get(bot, key)

        async def run(click, offered):
            await self.confirm_batch(click, ninja, key, actor, targets)

        token = await self.confirmations.offer(
            event, f'确认对当前批次中的 {len(batch["items"])} 个账号批量改密？',
            label='批量改密全部', state=state, run=run, business_group=group, delivery_gate=deliverable,
        )
        if token in self.confirmations.pending:
            self.confirmations.pending[token]['menu_action'] = ('batch_review', key, actor, targets)

    async def update(self, updater, event):
        try:
            if self.active and self.is_owner(event):
                result = await updater.update_to_latest()
                if self.active and self.is_owner(event):
                    await self.reply(event, result.get('message') or '更新器已返回，请查看进度')
        except Exception as error:
            self.ctx.log.error(f'主人菜单更新失败: {type(error).__name__}')

    def start(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def known(self, bot, group):
        facts = self.module('group_state')
        page = await facts.members(bot, group, limit=100)
        rows = list(page['members'])
        while page['next_cursor']:
            page = await facts.members(bot, group, cursor=page['next_cursor'], limit=100, version=page['version'], generation=page['generation'])
            rows += page['members']
        return rows

    async def stamp(self, bot, group):
        facts = self.module('group_state')
        page = await facts.members(bot, group, limit=1)
        acl = self.module('access_control')
        snapshot = await acl.access_snapshot(bot, 'ninja3') if acl else {}
        return page['generation'], page['version'], snapshot.get('generation'), snapshot.get('version')

    async def listing(self, event, group, kind, page):
        from plugins.ninja3.owner_commands import group_query_denial_scopes

        bot = event.appid
        acl = self.module('access_control')
        if not acl:
            await self.unavailable(event, '授权模块未启用')
            return
        ninja = self.ninja(bot)
        if not ninja:
            await self.unavailable(event, '忍3未启用')
            return
        await ninja.declare(acl, bot)
        before = await self.stamp(bot, group)
        snapshot = await acl.access_snapshot(bot, 'ninja3')
        known = {r['member']: r for r in await self.known(bot, group)}
        if kind == 'members':
            ids = list(known)
        elif kind == 'grants':
            ids = list(dict.fromkeys(r['member'] for r in snapshot['grants'] if r['group'] == group))
        elif kind == 'denies':
            # Include global sources and apply evaluate's denial semantics below.
            ids = list(dict.fromkeys([*known, *(r['member'] for r in snapshot['denies'] if r['member'] and r['group'] in {'', group})]))
            ids = [m for m in ids if (await acl.evaluate(bot, 'ninja3', 'query', group, m, action='invoke')).get('denies')]
        else:
            ninja = self.require_ninja(bot)
            notices = [r for r in await ninja.store.all(bot, 'notices') if r.get('group') == group]
            ids = list(dict.fromkeys(r['member'] for r in notices))
        page = min(max(0, page), max(0, (len(ids)-1)//4))
        title = {'members': '成员列表', 'grants': '授权列表', 'denies': '拉黑列表', 'notices': '未授权查询通知'}[kind]
        lines, rows = [f'{title}（{len(ids)} 人，第 {page+1} 页）'], []
        broad_denials = False
        if kind == 'denies' and not ids:
            # An empty member ID matches only all-member rules.
            decision = await acl.evaluate(bot, 'ninja3', 'query', group, '', action='invoke')
            broad_denials = bool(decision.get('denies'))
        for i, member in enumerate(ids[page*4:page*4+4], 1):
            decision = await acl.evaluate(bot, 'ninja3', 'query', group, member, action='invoke')
            name = await display_member(bot, member)
            if kind == 'denies':
                local, broad = group_query_denial_scopes(decision.get('denies', []), group, member)
                broad_denials |= broad
                scope = '本群与宽范围' if local and broad else ('本群' if local else '宽范围')
                lines.append(f'{i}. {name} · 已拉黑（{scope}）')
                if local:
                    rows.append([(f'{i}. 解除本群拉黑', ('member', '解除拉黑', member))])
                continue
            denied = bool(decision.get('denies')) or decision['reason'] == 'framework_denied'
            status = '已拉黑' if denied else ('已授权' if decision['allowed'] and decision['reason'] == 'explicit' else '未授权')
            if not decision['allowed'] and decision['reason'] in {'group_facts_recovery_required', 'group_facts_processing', 'membership_unverified'}:
                status += '（待处理）'
            lines.append(f'{i}. {name} · {status}')
            if kind == 'notices':
                records = [r for r in notices if r['member'] == member]
                count = sum(r.get('count', 1) for r in records)
                outcomes = {'sent': '已通知', 'failed': '通知失败', 'unknown': '送达未知', 'unavailable': '无私聊地址', 'not_attempted': '未通知'}
                delivery = '、'.join(dict.fromkeys(outcomes.get(r.get('notification'), '待处理') for r in records))
                lines.append(f'查询 {count} 次；{delivery}')
            operations = [('撤销', '撤销'), ('拉黑', '拉黑')] if kind == 'grants' else [('授权', '授权'), ('撤销', '撤销'), ('拉黑', '拉黑')]
            rows.append([(label, ('member', op, member)) for label, op in operations])
        if broad_denials:
            lines.append('宽范围拉黑请在后台「授权管理」处理')
        nav = []
        if page:
            nav.append(('上一页', ('list', kind, page-1)))
        if (page+1)*4 < len(ids):
            nav.append(('下一页', ('list', kind, page+1)))
        nav.append(('返回', ('access',)))
        rows.append(nav)
        if before != await self.stamp(bot, group):
            await self.unavailable(event, '名单状态已变化，请重新打开')
            return
        title = '\n'.join(lines)
        card_stamp = (kind, *before)
        if event.group_id:
            facts = self.module('group_state')

            def check():
                state = facts.states.get(bot, {}).get('groups', {}).get(group, {})
                access = acl.scope_states.get((bot, 'ninja3'), {})
                return (facts is self.module('group_state') and acl is self.module('access_control') and facts.active and acl.active
                        and before == (facts.generation, state.get('version', 0), acl.generation, access.get('version'))
                        and not facts.pending_writes.get(bot) and (bot, 'ninja3') not in acl.scope_pending)

            await self.deliver_list(event, group, title, rows, len(ids), stamp=card_stamp, send_check=check)
        else:
            # stamp carries list kind only for a safe reset to the first page.
            await self.show(event, group, title, rows, stamp=card_stamp)

    async def address(self, bot, actor):
        if (bot, actor) in self.addresses:
            return self.addresses[(bot, actor)]
        ninja = self.ninja(bot)
        owner = await ninja.store.get(bot, 'owners', 'observed_c2c') if ninja else None
        if owner and owner.get('authenticated_id') == actor:
            return owner['private_id']
        return None

    async def deliver_list(self, event, group, title, rows, count, *, send_check, stamp=None):
        from plugins.ninja3.service import Ninja3
        address = await self.address(event.appid, event.raw_user_id)
        sender = self.sender(event.appid)
        result = 'unavailable'
        if address and sender:
            content, buttons, token, _ = await self.card(event.appid, event.raw_user_id, '', group, title, rows, stamp=stamp)

            def check():
                return self.active and self.is_owner(event) and send_check()
            try:
                if check():
                    result = Ninja3.outcome(await sender.send_to_user(address, content, buttons=buttons, send_check=check))
            except Exception:
                result = 'unknown'
            if result in {'failed', 'unavailable'}:
                await self.store.delete(event.appid, 'cards', token)
        await self.reply(event, '已私聊发送' if result == 'sent' else f'共 {count} 人；' + ('私聊未确认送达，请私聊打开主人菜单' if result == 'unknown' else '私聊不可用，请私聊打开主人菜单'))

    async def ninja_list(self, event, group, kind, page, back=None):
        ninja, bot = self.require_ninja(event.appid), event.appid
        revision = ninja.revision(bot)
        if back is None:
            back = ('password_results',) if kind == 'batches' else ('ninja',)
        if kind == 'batches' and event.group_id:
            visible = {item['id'] for item in await self.group_accounts(ninja, event)}
            items = [batch for batch in await ninja.password_batches.list(bot)
                     if all(item['account'] in visible for item in batch['items'])]
        elif event.group_id:
            items = await self.group_accounts(ninja, event)
        elif kind in {'rotation_accounts', 'password_accounts', 'select_accounts'}:
            items = await ninja.store.project(bot, 'accounts', ('id', 'name', 'identity_version'))
        else:
            items = await (ninja.password_batches.list(bot) if kind == 'batches' else ninja.manage_account(bot, 'list'))
        page = min(max(page, 0), max(0, (len(items)-1)//4))
        title = {'rotation_accounts': '自动改密 · 选账号', 'password_accounts': '单账号改密 · 选账号'}.get(kind, '忍3')
        lines = [f'{title} · {len(items)} 项，第 {page+1} 页']
        rows = []
        if kind == 'select_accounts' and page == 0:
            # Four account rows plus navigation; the all action sits in navigation.
            lines.append('全部将固定当前账号范围，随后按钮确认')
        for index, item in enumerate(items[page*4:page*4+4], start=page*4+1):
            if kind == 'batches':
                lines.append(ninja.batch_summary(item, detailed=not bool(event.group_id)))
                rows.append([('查看进度', ('batch_get', item['id'], (kind, page, back))), ('取消未开始项', ('batch_cancel', item['id'], (kind, page, back)))])
            elif kind in {'rotation_accounts', 'password_accounts'}:
                lines.append(f'{index}. {format_group(item["id"], item["name"])}')
                target = item['target'] if event.group_id else item.get('identity_version')
                parent = (kind, page, back)
                action = ('rotation_account', item['id'], parent, item.get('target')) if kind == 'rotation_accounts' else (
                    'password_select', item['id'], target, parent)
                rows.append([(f'选择 {index}', action)])
            else:
                # Use the management projection, then mask login before displaying it.
                label = format_group(item['id'], item['name'])
                masked = '…' + item.get('login', '')[-2:] if item.get('login') else '已脱敏'
                lines.append(f'{label} · {masked}')
                rows.append([('选择此账号' if kind == 'select_accounts' else '改密', ('select', item['id'], item.get('target', item.get('identity_version'))))])
        nav = []
        if page:
            nav.append(('上一页', (kind, page-1, back)))
        if (page+1)*4 < len(items):
            nav.append(('下一页', (kind, page+1, back)))
        if kind == 'select_accounts' and items:
            if event.group_id:
                targets = [item['target'] for item in items]
                nav.append(('本群全部', ('select', None, targets)))
            else:
                nav.append(('全部', ('select', None)))
        nav.append(('返回', back))
        await self.show(event, group, '\n'.join(lines), rows+[nav],
                        tips=(GROUP_ROTATION_TIPS if event.group_id else ROTATION_TIPS) if kind == 'rotation_accounts' else None,
                        send_check=(lambda: self.group_delivery(event, ninja, revision)) if event.group_id else None)

    async def rotation_account(self, event, group, action, session):
        from plugins.ninja3.owner_commands import TargetStateChangedError
        from plugins.ninja3.password_rotation import DEFAULT_CRON, DEFAULT_TIMEZONE, CronRequiredError, schedule_error

        kind, account, parent, *args = action
        target, *change = args if isinstance(parent, (tuple, list)) else [None, *args]
        if isinstance(parent, int):
            parent = ('rotation_accounts', parent)
        bot = event.appid
        ninja = self.require_ninja(bot)
        revision = ninja.revision(bot)
        tips = GROUP_ROTATION_TIPS if event.group_id else ROTATION_TIPS
        if (event.group_id and target is None) or (kind == 'rotation_set' and len(change) != 3):
            await self.unavailable(event, '菜单状态已变化，请重新选择账号', tips=tips)
            return

        def allowed():
            return self.ninja(bot) is ninja and self.valid(event, session)

        guard = self.account_guard(event, ninja, [target]) if event.group_id else None
        notice = error = ''
        try:
            result = await ninja.rotation.switches(bot, account, change if kind == 'rotation_set' else None, allowed=allowed, guard=guard, group=event.group_id)
            if kind == 'rotation_set':
                notice = '设置已保存'
        except CronRequiredError as rejection:
            if event.group_id:
                await self.reply(event, '自动改密计划暂不可用，请稍后重试')
                return
            error = str(rejection)
            result = await ninja.rotation.switches(bot, account, allowed=allowed)
        except TargetStateChangedError:
            result = None
        if result is None or not allowed():
            await self.unavailable(event, '账号不存在或菜单状态已变化，请重新选择账号', tips=tips)
            return
        name, enabled, settings, digest = result
        cron = settings['cron']
        timezone = settings['timezone']
        zone_name = '北京时间' if timezone == DEFAULT_TIMEZONE else (timezone or '未填写时区')
        plan = '每周五 03:00' if cron == DEFAULT_CRON else (cron or '未填写计划')
        lines = [format_group(account, name)]
        rows = []
        for field, label in ROTATION_LABELS.items():
            value = settings[field]
            state = '开启' if value else '关闭'
            if field == 'cron_enabled':
                state += f'（{plan}，{zone_name}）'
            lines.append(f'{label}：{state}')
            if enabled:
                rows.append([(('关闭' if value else '开启') + label, ('rotation_set', account, parent, target, field, not value, digest))])
        if not enabled:
            lines.append('账号已停用，请先到后台启用')
        elif notice:
            lines.append(notice)
        if error := error or schedule_error(settings):
            lines.append('自动改密计划暂不可用' if event.group_id else f'请到后台检查定时改密设置：{error}')
        if enabled and not ninja.password_change_ready(bot):
            lines.append('改密暂不可用。恢复后，开启的规则会自动运行。')
        rows.append([('返回', parent)])
        await self.show(event, group, '\n'.join(lines), rows, tips=tips,
                        send_check=(lambda: self.group_delivery(event, ninja, revision)) if event.group_id else None)

    @staticmethod
    def recovery_scope(snapshot):
        from modules.group_state.state import member_departed

        groups = sorted(
            (group['group'], sorted((row['member'], row.get('cycle'), member_departed(row)) for row in group['members'].values()))
            for group in snapshot['groups']
        )
        count = sum(len(members) for _, members in groups)
        skipped = sum(departed for _, members in groups for _, _, departed in members)
        scope = (
            f'将恢复全部 {len(groups)} 个群。请确认记录中的 {count - skipped} 人一直在群。'
            f'\n跳过 {skipped} 名已退群成员。确认后会恢复这次入群期间仍有效的查密授权。'
        )
        stamp = sha256(json.dumps((snapshot['generation'], groups)).encode()).hexdigest()
        return scope, stamp

    async def recover(self, event, group, *, confirm, snapshot=None):
        from modules.group_state.state import member_departed
        from modules.group_state.text import REASONS
        facts, bot = self.module('group_state'), event.appid
        if snapshot is None:
            snapshot = await facts.snapshot(bot)
        groups = [g['group'] for g in snapshot['groups']]
        count, total, skipped, reason = 0, 0, 0, ''
        batch = uuid4().hex if confirm else None

        def owner_current():
            return self.active and self.is_owner(event) and facts is self.module('group_state')

        try:
            if confirm:
                # Read all pages before any write; fixed IDs never grow during execution.
                versions = {group: await facts.members(bot, group, limit=1) for group in groups}
                records = {group: await self.known(bot, group) for group in groups}
                targets = {group: [r['member'] for r in rows if not member_departed(r)] for group, rows in records.items()}
                skipped = sum(member_departed(r) for rows in records.values() for r in rows)
                total = sum(len(ids) for ids in targets.values())
                for target_group in groups:
                    if records[target_group] != await self.known(bot, target_group):
                        raise ValueError('已记录成员范围变化')
                latest = await facts.snapshot(bot)
                if self.recovery_scope(latest)[1] != self.recovery_scope(snapshot)[1]:
                    raise ValueError('已记录成员范围变化')
                for target_group, members in targets.items():
                    for member in members:
                        if not owner_current():
                            raise ValueError('主人或模块状态变化')
                        current = await facts.members(bot, target_group, limit=1)
                        if any(current[k] != versions[target_group][k] for k in ('version', 'generation')):
                            raise ValueError('已记录成员范围变化')
                        result = await facts.confirm_member(
                            bot, target_group, member, evidence=f'主人在主人菜单批量确认（消息 {event.message_id or "未知"}）',
                            expected_version=versions[target_group]['version'], join_recovery_batch=batch,
                        )
                        if result.get('source') != 'owner_confirmed' or result.get('status') != 'present' or result.get('reason'):
                            raise ValueError('成员确认未完成')
                        count += 1
                        current = await facts.members(bot, target_group, limit=1)
                        if any(current[k] != result[k] for k in ('version', 'generation')):
                            raise ValueError('已记录成员范围变化')
                        versions[target_group] = current
                for target_group in groups:
                    current = await facts.members(bot, target_group, limit=1)
                    if any(current[k] != versions[target_group][k] for k in ('version', 'generation')):
                        raise ValueError('已记录成员范围变化')
            if not owner_current():
                raise ValueError('主人或模块状态变化')
            if confirm:
                success = await facts.rebuild(
                    bot, join_recovery_batch=batch, expected_confirmations=total, join_recovery_allowed=owner_current,
                )
            else:
                success = await facts.rebuild(bot)
            recovery = (await facts.snapshot(bot))['recovery']
            ready = success and recovery['ready'] and not recovery['pause']
            reason = REASONS.get(recovery['pause'] or recovery['reason'], recovery['pause'] or recovery['reason'])
        except (ValueError, RuntimeError, sqlite3.Error, OSError) as error:
            ready = False
            reason = str(error) if isinstance(error, ValueError) else type(error).__name__
        if confirm:
            if ready:
                result = f'✅ {len(groups)} 个群已恢复。已确认 {count} 人，跳过 {skipped} 名已退群成员。\n原来仍有效的查密授权已恢复。'
            else:
                result = f'恢复未完成，已确认 {count}/{total} 人。{reason or "群状态待核验"}\n查密授权尚未恢复，请重新确认。'
            await self.reply(event, result)
        elif ready:
            await self.reply(event, f'{len(groups)} 个群已恢复。')
        else:
            # Rebuilding re-verifies members not confirmed since the last baseline; a Bot
            # without member permission leaves them pending until the owner confirms them.
            unverified = await self.unverified(bot, groups)
            text = f'QQ 没有开放成员核验权限，还有 {unverified} 人需要主人确认。' if unverified else f'恢复未完成，{reason or "群状态待核验"}'
            snapshot = await facts.snapshot(bot)
            confirmation_scope, stamp = self.recovery_scope(snapshot)
            await self.show(event, group, text + '\n' + confirmation_scope, [[('全部确认在群并恢复', ('recover_all', stamp))]])

    async def unverified(self, bot, groups):
        from modules.group_state.state import member_departed
        try:
            rows = [r for g in groups for r in await self.known(bot, g)]
        except (ValueError, RuntimeError, sqlite3.Error, OSError):
            return 0
        return sum(not member_departed(r) and not r.get('reliable') and r.get('reason') == 'permission_denied' for r in rows)

    async def available(self, facts):
        # The availability hook runs before ModuleManager publishes setup's return.
        for status in self.ctx.connection_statuses:
            if status.phase in {'ready', 'resumed'}:
                await self.push_pending(status.appid, facts=facts)

    async def connection(self, status):
        if status.phase not in {'ready', 'resumed'}:
            return
        await self.push_pending(status.appid)

    async def push_pending(self, bot, *, facts=None):
        from plugins.ninja3.service import Ninja3
        facts, sender = facts or self.module('group_state'), self.sender(bot)
        if not self.active or bot in self.pushed or not facts or not sender:
            return
        snapshot = await facts.snapshot(bot)
        if not snapshot['groups'] or (snapshot['recovery']['ready'] and not snapshot['recovery']['pause']):
            return
        # Mark before transport; rejected/unknown startup cards are never retried.
        self.pushed.add(bot)
        names = [await display_group(bot, g['group']) for g in snapshot['groups']]
        for actor in (cfg.get_bot_config(bot) or {}).get('owner_ids', []):
            if actor in get_blacklist_map(bot, 'user'):
                continue
            address = await self.address(bot, actor)
            if not address:
                self.ctx.log.info('主人菜单恢复推送不可用: no_c2c_address')
                continue
            scope, stamp = self.recovery_scope(snapshot)
            title = '待恢复群：\n' + '\n'.join(names) + '\n' + scope
            recover = ('recover_all', stamp)
            content, buttons, token, _ = await self.card(bot, actor, '', '', title, [[('全部确认在群并恢复', recover)]])
            def check(actor=actor):
                return self.active and actor in (cfg.get_bot_config(bot) or {}).get('owner_ids', []) and actor not in get_blacklist_map(bot, 'user')
            try:
                result = await sender.send_to_user(address, content, buttons=buttons, send_check=check)
                outcome = Ninja3.outcome(result)
                if outcome == 'failed':
                    data = result[1] if isinstance(result, tuple) and len(result)>1 else result
                    code = data.get('code') if isinstance(data, dict) else None
                    # Only the platform code, never its response body or group list.
                    self.ctx.log.info(f'主人菜单恢复推送拒绝 code={code if isinstance(code, (int, str)) else "unknown"}')
                    await self.store.delete(bot, 'cards', token)
            except Exception:
                self.ctx.log.info('主人菜单恢复推送: unknown')

    async def close(self):
        self.active = False
        self.confirmations.pending.clear()
        if self.subscription:
            self.subscription.cancel()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        async with self.action_lock:
            self.store.close()
