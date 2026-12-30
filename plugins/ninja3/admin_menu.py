"""Group-admin cards. Every action carries only server-held scope and authority."""

import sqlite3

from . import group_admin as authority
from . import service
from .owner_commands import TargetStateChangedError, mention_target
from .password_tasks import GuardRefusedError, TaskError


class AdminMenu:
    def __init__(self, plugin):
        self.plugin = plugin

    @property
    def admins(self):
        return self.plugin.group_admin

    @staticmethod
    def context(event):
        return dict(bot=event.appid, group=event.group_id, actor=event.raw_user_id)

    async def gate(self, event, stamp):
        return await self.admins.revalidate(stamp, **self.context(event), permission=stamp.permission)

    async def open(self, event):
        bot, group, actor = self.context(event).values()
        plugin = self.plugin
        revision = plugin.revision(bot)
        try:
            stamp, switches, _, _ = await self.admins._authority(bot, group, actor, '')
            state = await plugin.emergency.status(bot, group=group)
            transition = plugin.emergency.transition_state(state)
            active = state['state'] in {'starting', 'active'}
            paused = not plugin.emergency.current(bot, group)
            opened = await plugin.store.get(bot, 'groups', group)
            available = bool(
                opened
                and opened['enabled']
                and any(row['enabled'] and group in row['open_groups'] for row in await plugin.store.project(bot, 'accounts', service.DIRECTORY))
            )
            title = '忍3 · 管理员菜单'
            if active:
                title += '\n' + plugin.group_emergency_summary(state)
            if plugin.emergency.active(bot):
                title += '\n全局紧急模式已开启，查密和授权已暂停。'
            rows = []
            query_gate = None
            if available and not paused:
                accounts, query_gate = await self.query_directory(event)
                if accounts:
                    rows.append([('账号列表', (stamp, 'list', 0)), ('账号详情', (stamp, 'details', 0))])
            for permissions in (('single', 'batch'), ('sync', 'member_query'), ('emergency',)):
                row = []
                for permission in permissions:
                    if not switches[permission][0] or not (available or permission == 'emergency' and active):
                        continue
                    action_stamp = await self.admins.authorize(bot, group, actor, permission)
                    label = authority.PERMISSIONS[permission]
                    if permission == 'emergency':
                        label = ('退出' if active else '开启') + label
                    if permission == 'member_query' and paused:
                        label += '（暂停）'
                    row.append((label, (action_stamp, 'start', (transition, active, paused))))
                if row:
                    rows.append(row)
            authority_gate = await self.gate(event, stamp)

            def gate():
                return authority_gate() and plugin.unchanged(bot, revision) and (query_gate is None or query_gate())

            if rows:
                await plugin.offer(event, title, [item for row in rows for item in row], gate, scoped=True, row_sizes=[len(row) for row in rows])
            else:
                await plugin.reply(event, title + '\n本群暂未开放管理功能', gate=gate)
            return True
        except (service.BusinessError, TargetStateChangedError, sqlite3.Error, OSError, RuntimeError, ValueError):
            return False

    async def shortcut(self, event, command, alias):
        plugin = self.plugin
        bot, group, actor = self.context(event).values()
        try:
            if await self.admins.identity(bot, group, actor) is None:
                return False
            if command == '账号详情':
                await self.open_query(event, 'details', alias=alias)
                return True
            if command in {'紧急模式', '本群紧急模式'} and alias is None:
                state = await plugin.emergency.status(bot, group=group)
                action = 'exit' if state['state'] in {'starting', 'active'} else 'enter'
                await plugin.group_emergency_action(
                    event, action, expected=plugin.emergency.transition_state(state), after=self.open)
                return True
            permission = {'改密': 'single', '单账号改密': 'single', '同步密码': 'sync'}.get(command)
            if permission is None:
                await plugin.reply(event, '请使用本群管理员菜单中已开放的功能')
                return True
            stamp = await self.admins.authorize(bot, group, actor, permission)
            gate = await self.gate(event, stamp)
            if alias is None:
                await self.directory(event, stamp, gate, (0, ()))
                return True
            target = next((target for target in await self.admins.directory(stamp) if target.name == alias), None)
            if target is None:
                await plugin.reply(event, '本群没有可管理的匹配账号', gate=gate)
                return True
            await self.account_action(event, stamp, (target.id,), target=target)
        except service.BusinessError as error:
            await plugin.reply(event, str(error))
        except (TargetStateChangedError, TaskError, sqlite3.Error, OSError, RuntimeError, ValueError):
            await plugin.reply(event, '菜单已失效，再发一次“管理员菜单”吧。')
        return True

    async def open_query(self, event, step, *, alias=None):
        stamp, _, _, _ = await self.admins._authority(event.appid, event.group_id, event.raw_user_id, '')
        await self.query_card(event, stamp, await self.gate(event, stamp), step, 0, alias=alias)

    async def select(self, event, action, menu=None):
        stamp, step, value = action
        plugin = self.plugin
        try:
            gate = await self.gate(event, stamp)
            if not gate():
                raise TargetStateChangedError
            if step == 'home':
                await self.open(event)
            elif step in {'list', 'details', 'detail'}:
                await self.query_card(event, stamp, gate, step, value, menu=menu)
            elif step == 'credentials':
                if plugin.emergency.current(stamp.bot, stamp.group):
                    await plugin.query(event, resource=value, menu=menu, guard=gate)
                else:
                    await plugin.reply(event, '紧急模式已开启，成员查询暂停', gate=gate)
            elif step == 'receipt':
                await self.receipt(event, *value)
            elif stamp.permission == 'emergency':
                expected, active, _ = value
                await plugin.group_emergency_action(event, 'exit' if active else 'enter', expected=expected, menu_gate=lambda _: gate(), after=self.open)
            elif stamp.permission == 'member_query':
                await self.admins.require_query_scope(stamp.bot, stamp.group)
                if not gate():
                    raise TargetStateChangedError
                if not plugin.emergency.current(stamp.bot, stamp.group) or step == 'start' and value[2]:
                    await plugin.reply(event, '成员查密授权已暂停', gate=gate)
                elif step == 'start':
                    await plugin.offer(
                        event,
                        '成员查密授权',
                        [
                            ('授权查密', (stamp, 'member', True)),
                            ('撤销查密', (stamp, 'member', False)),
                            ('返回', (stamp, 'home', None)),
                        ],
                        gate,
                        scoped=True,
                    )
                else:
                    command = '授权查密' if value else '撤销查密'
                    await plugin.offer(event, f'请发送「@机器人 {command} @目标成员」', [('返回', (stamp, 'home', None))], gate, scoped=True)
            elif step in {'start', 'directory'}:
                await self.directory(event, stamp, gate, (0, ()) if step == 'start' else value)
            elif step == 'scoped_account':
                await self.account_action(event, stamp, (value.id,), target=value)
            else:
                await self.account_action(event, stamp, value)
        except service.AdminPermissionDisabledError as error:
            # A single-account batch may instead be missing the separate single permission.
            if error.permission == stamp.permission:
                await plugin.reply(event, f'「{authority.PERMISSIONS[error.permission]}」已关闭，请重新打开管理员菜单。')
            else:
                await plugin.reply(event, str(error))
        except (TaskError, service.BusinessError) as error:
            await plugin.reply(event, str(error))
        except (TargetStateChangedError, sqlite3.Error, OSError, RuntimeError, ValueError):
            await plugin.reply(event, '菜单已失效，再发一次“管理员菜单”吧。')

    async def query_directory(self, event, menu=None):
        """Use the same authorization and delivery checks as text queries."""
        plugin = self.plugin
        bot, group, actor = self.context(event).values()
        revision = plugin.revision(bot)
        if not plugin.emergency.current(bot, group):
            return [], None
        directory = await plugin.queryable_directory(bot, group, actor)
        if not directory:
            return [], None
        accounts, acl, decisions = directory
        ids = [account['id'] for account in accounts]
        return accounts, lambda: plugin.current(event, revision, acl, decisions, menu, account_ids=ids)

    async def query_card(self, event, stamp, gate, step, value, *, menu=None, alias=None):
        accounts, query_gate = await self.query_directory(event, menu)
        if not accounts:
            await self.plugin.reply(event, '本群暂时没有能查的账号。', gate=gate)
            return

        def current():
            return gate() and query_gate()

        if step == 'detail' or alias is not None:
            key, expected = ('name', alias) if alias is not None else ('id', value)
            for index, account in enumerate(accounts):
                if account[key] == expected:
                    page = index // 6
                    break
            else:
                await self.plugin.reply(event, '没找到这个账号。', gate=current)
                return
            scope = '多群共用' if len(account['open_groups']) > 1 else '仅本群开放'
            title = f'{account["name"]} · {scope}\n点「查看账密」后，账号和密码会发到群里。'
            items = [('查看账密', (stamp, 'credentials', account['id'])), ('返回', (stamp, 'details', page))]
        else:
            page = value
            last = (len(accounts) - 1) // 6
            if not 0 <= page <= last:
                raise TargetStateChangedError
            title = self.plugin.directory_title(page, last, details=step == 'details')
            target = 'credentials' if step == 'list' else 'detail'
            items = [(a['name'], (stamp, target, a['id'])) for a in accounts[page * 6 : (page + 1) * 6]]
            if page:
                items.append(('上一页', (stamp, step, page - 1)))
            if page < last:
                items.append(('下一页', (stamp, step, page + 1)))
            items.append(('返回', (stamp, 'home', None)))
        await self.plugin.offer(event, title, items, current, scoped=True)

    async def directory(self, event, stamp, gate, selection):
        page, selected = selection
        targets = await self.admins.directory(stamp)
        if not targets:
            await self.plugin.reply(event, '本群暂无可管理账号', gate=gate)
            return
        batch = stamp.permission == 'batch'
        title = authority.PERMISSIONS[stamp.permission] + '\n请选择本群账号'
        if batch:
            title += f'（已选 {len(selected)} 个）'
        items = []
        start = page * 5
        for target in targets[start : start + 5]:
            if batch:
                ids = tuple(key for key in selected if key != target.id) if target.id in selected else (*selected, target.id)
                items.append((('取消 ' if target.id in selected else '选择 ') + target.name, (stamp, 'directory', (page, ids))))
            else:
                items.append((target.name, (stamp, 'scoped_account', target)))
        if page:
            items.append(('上一页', (stamp, 'directory', (page - 1, selected))))
        if start + 5 < len(targets):
            items.append(('下一页', (stamp, 'directory', (page + 1, selected))))
        if batch:
            items.append(('本群全部', (stamp, 'account', None)))
            if selected:
                items.append(('核对已选账号', (stamp, 'account', selected)))
        items.append(('返回', (stamp, 'home', None)))
        await self.plugin.offer(event, title, items, gate, scoped=True)

    async def account_action(self, event, stamp, ids, *, target=None):
        plan = await self.admins.plan(**self.context(event), permission=stamp.permission, ids=ids)
        if plan.authority != stamp or (target is not None and plan.targets != (target,)):
            raise TargetStateChangedError
        if stamp.permission == 'sync':
            await self.plugin.password_sync.open(event, plan=plan, back=self.open)
            return
        await self.rotate(event, plan)

    async def member_command(self, event, granting):
        try:
            if not await self.admins.member_command_allowed(event):
                return True
            target = mention_target(event)
            if target is None:
                await self.plugin.reply(event, '请在本群 @ 一位普通成员')
            else:
                await self.admins.offer_query(event, target, granting, after=self.open)
        except service.BusinessError as error:
            await self.plugin.reply(event, str(error))
        except (TargetStateChangedError, sqlite3.Error, OSError, RuntimeError, ValueError):
            await self.plugin.reply(event, '菜单已失效，再发一次“管理员菜单”吧。')
        return True

    async def rotate(self, event, plan):
        plugin = self.plugin
        stamp = plan.authority
        bot, group, actor = stamp.bot, stamp.group, stamp.actor
        batch = stamp.permission == 'batch'
        if not plugin.password_change_ready(bot):
            await plugin.reply(event, '随机改密暂不可用，请联系主人')
            return
        async def validate(item=None):
            try:
                return await self.admins.revalidate_plan(plan, bot=bot, group=group, actor=actor, permission=stamp.permission, item=item)
            except service.BusinessError as error:
                raise TargetStateChangedError from error

        gate = await validate()

        def selection_guard(_conn):
            if not gate():
                raise TargetStateChangedError

        ids = [target.id for target in plan.targets]
        if batch:
            job = await plugin.password_batches.select(bot, actor, ids, admin_group=group, guard=selection_guard)
        else:
            job = await plugin.password_tasks.select(bot, ids[0], actor, admin_group=group, guard=selection_guard)
            if job['state'] != 'selected':
                await plugin.reply(event, '该账号已有未结束的改密任务', gate=gate)
                return
        label = authority.PERMISSIONS[stamp.permission]
        names = '、'.join(target.name for target in plan.targets)
        prompt = f'给{names}换随机密码？'
        if plan.shared_count:
            prompt += f'\n其中 {plan.shared_count} 个账号也在其他群使用，改完后旧密码会失效。'

        async def state():
            await validate()
            return {'authority': stamp}

        async def cancel():
            gate = await validate()

            # Repeated cards can share one selection. A confirmation on another
            # card must not turn this click into a stop request for a live job.
            def selection_guard(current):
                if (current['state'], current.get('admin_group'), current['actor']) != ('selected', group, actor) or not gate():
                    raise TargetStateChangedError

            jobs = plugin.password_batches if batch else plugin.password_tasks
            await jobs.cancel(bot, job['id'], selection_guard=selection_guard)

        async def run(click, _snapshot):
            gate = await validate()

            def guard(_conn):
                if not gate():
                    raise GuardRefusedError('本群改密授权已变化')

            async def item_gate(item):
                try:
                    return await validate(item)
                except TargetStateChangedError as error:
                    raise GuardRefusedError('本群批次授权或账号范围已变化') from error

            try:
                if batch:
                    started = await plugin.password_batches.confirm(bot, job['id'], actor, admin_group=group, gate=gate, item_gate=item_gate)
                else:
                    started = await plugin.password_tasks.confirm(
                        bot,
                        job['id'],
                        actor,
                        admin_group=group,
                        guard=guard,
                        start_guard=lambda _conn, _submitting: gate(),
                    )
                    if started['id'] != job['id']:
                        await plugin.reply(click, '该账号已有未结束的改密任务')
                        return
                if started['state'] == 'cancelled':
                    raise TargetStateChangedError
                await self.receipt(click, plan, started['id'])
            except TaskError:
                await plugin.reply(click, '改密暂未完成，请重新打开管理员菜单')

        gate = await validate()
        await self.admins.confirmations.offer(
            event,
            prompt,
            label=label,
            state=state,
            run=run,
            before_cancel=cancel,
            business_group=group,
            initiator='发起人',
            fallback='请重新打开管理员菜单',
            delivery_gate=gate,
            after=self.open,
        )

    async def receipt(self, event, plan, key):
        plugin = self.plugin
        stamp = plan.authority
        batch = stamp.permission == 'batch'
        try:
            gate = await self.admins.revalidate_plan(plan, **self.context(event), permission=stamp.permission)
        except (service.BusinessError, TargetStateChangedError):
            await plugin.reply(event, '本群管理权限或账号范围已变化，请重新打开管理员菜单')
            return
        names = {target.id: target.name for target in plan.targets}
        if batch:
            record = await plugin.password_batches.get(stamp.bot, key)
            status = {'running': '进行中', 'finished': '已结束', 'interrupted': '已中断', 'cancelled': '已取消'}
            message = '本次批量改密' + status.get(record['state'], '未开始')
            message += '\n' + '\n'.join(f'{names[item["account"]]}：{service.OUTCOMES[item["outcome"]]}' for item in record['items'])
            pending = record['state'] == 'running'
        else:
            record = await plugin.password_tasks.get(stamp.bot, key)
            pending = record['state'] in {'prepared', 'preparing', 'submitting', 'verifying'}
            message = f'{names[record["account"]]} · ' + (
                '正在改密' if pending else '权限或范围已变化，未提交改密' if record['error'] == 'admin_scope_changed' else plugin.password_summary(record)
            )
        if (record.get('admin_group'), record['actor']) != (stamp.group, stamp.actor):
            raise TargetStateChangedError
        if pending:
            await plugin.offer(
                event,
                message,
                [
                    ('查看进度', (stamp, 'receipt', (plan, key))),
                    ('返回', (stamp, 'home', None)),
                ],
                gate,
                scoped=True,
            )
        else:
            await plugin.reply(event, message, gate=gate)
