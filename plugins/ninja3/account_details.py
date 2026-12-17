"""Owner-only QQ account cards. Button payloads contain opaque session references."""
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from .group_admin import blocked
from .owner_commands import Confirmations, TargetStateChangedError
from .password_rotation import DEFAULT_CRON, rotation_settings, rotation_timezone
from .password_tasks import TaskError, account_digest
from .storage import account_sync_target

FIELDS = ('id', 'name', 'enabled', 'open_groups', 'identity_version', 'scope_version')
PAGE_SIZE = 4
CARD_TTL = 300


@dataclass(frozen=True)
class AccountTarget:
    key: str
    identity: str
    scope_version: str | None
    enabled: bool
    groups: tuple[str, ...]
    chat_scope: tuple[str | None, ...]

    @classmethod
    def from_account(cls, account, chat_scope):
        return cls(account['id'], account_sync_target(account), account.get('scope_version'),
                   account['enabled'], tuple(account['open_groups']), chat_scope)


@dataclass(frozen=True)
class DetailLocation:
    target: AccountTarget
    page: int


class AccountDetails:
    def __init__(self, plugin):
        self.plugin = plugin
        self.cards = {}
        self.confirmations = Confirmations(plugin, prefix='n3:detail', menu=True)
        # #215 supplies an async handler(event, target, *, guard, back).
        self.sync_password = None

    def allowed(self, event):
        bot = event.appid
        return (self.plugin.active and self.plugin.plugin_available(bot)
                and not event.is_channel and not event.channel_id and bool(event.raw_user_id)
                and self.plugin.is_owner(event) and not blocked(bot, event.group_id, event.raw_user_id)
                and ((event.is_group and bool(event.group_id)) or (event.is_direct and not event.group_id)))

    def scope(self, conn, event):
        if not self.allowed(event):
            return None
        if not event.group_id:
            return ()
        if (event.appid, event.group_id) in self.plugin.departed_groups:
            return None
        row = conn.execute(
            "SELECT json_extract(payload,'$.enabled'), json_extract(payload,'$.scope_version') FROM extension_records WHERE bot=? AND collection='groups' AND id=?",
            (event.appid, event.group_id),
        ).fetchone()
        if not row or not row[0]:
            return None
        key = event.appid, event.group_id
        return row[1], self.plugin.group_departures.get(key), self.plugin.member_departures.get((*key, event.raw_user_id))

    def guard(self, conn, event, target, *, mutation=False):
        """Recheck on the same connection as the dependent read or mutation."""
        scope = self.scope(conn, event)
        if scope is None or scope != target.chat_scope:
            raise TargetStateChangedError
        bot, group = event.appid, event.group_id
        row = self.plugin.store._account_row(conn, bot, target.key, fields=FIELDS)
        account = json.loads(row) if row else None
        if (account is None or AccountTarget.from_account(account, scope) != target
                or (group and group not in target.groups)
                or (mutation and (not target.enabled or not self.plugin.emergency.current(bot, group or None)))):
            raise TargetStateChangedError
        return account

    async def directory(self, event):
        def read(conn):
            scope = self.scope(conn, event)
            if scope is None:
                return []
            projection = self.plugin.store._projection(FIELDS)
            rows = conn.execute(
                f"SELECT {projection} FROM extension_records WHERE bot=? AND collection='accounts' ORDER BY rowid",
                (event.appid,),
            )
            accounts = [json.loads(row) for (row,) in rows]
            return [(a['name'], AccountTarget.from_account(a, scope))
                    for a in accounts if not event.group_id or event.group_id in a['open_groups']]

        return await self.plugin.store.atomic(read)

    async def open(self, event, *, alias=None, back=None, sync=False):
        """Owner-menu entry. Scope comes from the actual QQ conversation."""
        if not self.allowed(event):
            await self.plugin.reply(event, '仅主人可在群聊或私聊查看账号详情')
            return
        try:
            if alias is None:
                await self.list_page(event, 0, back)
                return
            revision = self.plugin.revision(event.appid)
            accounts = await self.directory(event)
            for index, (name, target) in enumerate(accounts):
                if name == alias:
                    location = DetailLocation(target, index // PAGE_SIZE)
                    if sync:
                        await self.start_sync(event, location, back)
                    else:
                        await self.detail(event, location, back)
                    return
            await self.plugin.reply(event, '当前聊天中找不到这个账号别名',
                                    gate=lambda: self.allowed(event) and self.plugin.unchanged(event.appid, revision))
        except TargetStateChangedError:
            await self.changed(event, None, back)
        except (sqlite3.Error, OSError, ValueError, RuntimeError):
            await self.plugin.reply(event, '账号详情暂不可用，请稍后重试')

    async def show(self, event, title, rows, back, revision):
        now = self.plugin.clock()
        self.cards = {token: card for token, card in self.cards.items() if card[0] > now}
        token = uuid4().hex
        actions, buttons = [], []
        binding = self.binding(event)
        for row in rows:
            buttons.append([])
            for label, action in row:
                button = {'text': label[:40], 'type': 1, 'data': f'n3:detail:{token}:{len(actions)}'}
                if event.group_id:
                    button['list'] = [event.raw_user_id]
                buttons[-1].append(button)
                actions.append(action)
        self.cards[token] = (now + CARD_TTL, binding, actions, back)
        outcome = await self.plugin.reply(
            event, title, buttons=buttons,
            gate=lambda: self.allowed(event) and self.plugin.unchanged(event.appid, revision),
        )
        if outcome in {'failed', 'stale', 'unavailable'}:
            self.cards.pop(token, None)
        if outcome == 'failed':
            await self.plugin.reply(event, '按钮暂不可用，可发送「账号详情 别名」重试')

    @staticmethod
    def binding(event):
        return event.appid, event.raw_user_id, event.group_id

    async def click(self, event, token, index):
        card = self.cards.get(token)
        if (not self.allowed(event) or not card or card[0] <= self.plugin.clock()
                or card[1] != self.binding(event) or not 0 <= index < len(card[2])):
            await self.plugin.reply(event, '卡片已失效，请重新打开账号详情')
            return
        action, back = card[2][index], card[3]
        kind, *args = action
        location = args[0] if args and isinstance(args[0], DetailLocation) else None
        try:
            if kind == 'list':
                await self.list_page(event, args[0], back)
            elif kind == 'back':
                if back is not None:
                    await back(event)
            elif kind == 'detail':
                await self.detail(event, location, back, previous=args[1] if len(args) > 1 else None)
            elif kind == 'records':
                await self.detail(event, location, back, section='records', history_page=args[1])
            elif kind in {'rotation', 'rotation_set'}:
                await self.rotation(event, location, back, change=args[1:] if kind == 'rotation_set' else None)
            elif kind == 'password':
                await self.offer_password(event, location, back)
            elif kind == 'sync':
                await self.start_sync(event, location, back)
        except TargetStateChangedError:
            await self.changed(event, location, back)
        except (sqlite3.Error, OSError, ValueError, RuntimeError):
            await self.plugin.reply(event, '操作暂不可用，请重新打开账号详情')

    async def changed(self, event, location, back):
        if self.allowed(event):
            await self.list_page(event, location.page if location else 0, back, notice='目标状态已变化，请重新选择账号')

    async def list_page(self, event, page, back, *, notice=''):
        revision = self.plugin.revision(event.appid)
        accounts = await self.directory(event)
        page = min(page, max(0, (len(accounts) - 1) // PAGE_SIZE))
        rows = [[(name, ('detail', DetailLocation(target, page)))]
                for name, target in accounts[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]]
        nav = []
        if page:
            nav.append(('上一页', ('list', page - 1)))
        if (page + 1) * PAGE_SIZE < len(accounts):
            nav.append(('下一页', ('list', page + 1)))
        if back is not None:
            nav.append(('返回', ('back',)))
        title = f'账号详情 · 第 {page + 1} 页' if accounts else '当前聊天暂无开放账号'
        if notice:
            title = f'{notice}\n{title}'
        await self.show(event, title, rows + ([nav] if nav else []), back, revision)

    async def detail(self, event, location, back, *, previous=None, section=None, history_page=0):
        bot, group, target = event.appid, event.group_id, location.target
        revision = self.plugin.revision(bot)
        plugin = self.plugin

        def read(conn):
            if previous is not None:
                self.guard(conn, event, previous)
            account = self.guard(conn, event, target)
            state = plugin.rotation._read(conn, bot, target.key) or {'settings': {}}
            limit = PAGE_SIZE + 1 if section == 'records' else 1
            rows = conn.execute(
                "SELECT payload FROM ninja3_password_tasks WHERE bot=? AND account=? AND json_extract(payload,'$.state')!='selected' "
                "ORDER BY active DESC, rowid DESC LIMIT ? OFFSET ?",
                (bot, target.key, limit, history_page * PAGE_SIZE),
            )
            tasks = [json.loads(row) for (row,) in rows]
            active = bool(not history_page and tasks and tasks[0]['active'])
            return account['name'], state, tasks, active

        name, state, tasks, active = await plugin.store.atomic(read)
        records = [plugin.password_tasks._view(bot, task) for task in tasks]
        settings = rotation_settings(state['settings'])
        rows = []
        if section == 'records':
            lines = [f'{name} · 改密记录', *(self.record_line(record) for record in records[:PAGE_SIZE])]
            if not records:
                lines.append('暂无')
            nav = []
            if history_page:
                nav.append(('上一页', ('records', location, history_page - 1)))
            if len(records) > PAGE_SIZE:
                nav.append(('下一页', ('records', location, history_page + 1)))
            if nav:
                rows.append(nav)
            rows.append([('返回', ('detail', location))])
        else:
            latest = records[0] if records else None
            mode_current = plugin.emergency.current(bot, group or None)
            reasons = []
            if not target.enabled:
                reasons.append('账号已停用')
            if not mode_current:
                reasons.append('紧急模式暂停')
            if active:
                reasons.append('改密任务尚未解决')
            if group:
                reasons.extend(await self.query_reasons(bot, group, target.key))
            lines = [name, '状态：' + ('启用' if target.enabled else '停用'),
                     ('本群查询：' if group else '账号查询：') + ('暂停（' + '、'.join(reasons) + '）' if reasons else '开放，按成员授权查询'),
                     '最近改密：' + (self.record_line(latest) if latest else '暂无'), *self.rotation_lines(settings)]
            if state.get('deferred_cron') is not None:
                lines.extend((f'计划时间：{self.timestamp(state.get("last_cron"), settings["timezone"])}',
                              f'预计执行：{self.timestamp(state["deferred_cron"], settings["timezone"])}（尚未执行）'))
            record_button = ('改密记录', ('records', location, 0))
            if active:
                rows.append([('刷新状态', ('detail', location)), record_button])
                if latest['remote'] == 'unknown' and latest['state'] == 'paused':
                    status = plugin.password_tasks.verification_status(bot, tasks[0])
                    lines.append({
                        'available': '请在主人私聊或后台对当前任务发起核验。',
                        'exhausted': '核验次数已达上限，请人工核对。',
                    }.get(status, '当前任务暂不能核验，请稍后刷新。'))
                    if status == 'available' and not group:
                        lines.append(f'忍3核验 {latest["id"]}')
            else:
                if target.enabled and mode_current:
                    rows.append([('单账号改密', ('password', location)), ('同步密码', ('sync', location))])
                rows.append([('自动改密', ('rotation', location)), record_button])
            accounts = await self.directory(event)
            targets = [target for _, target in accounts]
            if target not in targets:
                raise TargetStateChangedError
            index = targets.index(target)
            nav = []
            for label, adjacent in (('上一个', index - 1), ('下一个', index + 1)):
                if 0 <= adjacent < len(targets):
                    nav.append((label, ('detail', DetailLocation(targets[adjacent], location.page), target)))
            if nav:
                rows.append(nav)
            rows.append([('返回', ('list', location.page))])
        await self.show(event, '\n'.join(lines), rows, back, revision)

    async def query_reasons(self, bot, group, key):
        from .service import CONSUMER, FUNCTION, BusinessError

        try:
            acl = self.plugin.access()
            snapshot = await acl.access_snapshot(bot, CONSUMER)
        except (BusinessError, sqlite3.Error, OSError, ValueError, RuntimeError):
            return ['查询授权暂不可用']
        policy = snapshot['functions'].get(FUNCTION, {})
        resource = snapshot['resources'].get(key, {})
        if group not in policy.get('groups', []) or (bot, CONSUMER) in acl.scope_pending or not resource.get('enabled'):
            return ['查询授权未开放']
        return []

    @staticmethod
    def timestamp(value, zone='Asia/Shanghai'):
        return datetime.fromtimestamp(value, rotation_timezone(zone) or rotation_timezone('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M %Z') if value is not None else '暂无'

    @classmethod
    def record_line(cls, task):
        if task['local'] == 'committed':
            result = '已改密'
        elif task['state'] in {'prepared', 'preparing', 'submitting', 'verifying'}:
            result = '处理中'
        elif task['remote'] in {'reported_success', 'verified_success'} or task['error'] == 'result_not_persisted':
            result = '待保存结果'
        elif task['remote'] == 'unknown':
            result = '结果待核验'
        else:
            result = '未改密'
        return f'{cls.timestamp(task.get("committed_at") or task["created_at"])} · {result}'

    @staticmethod
    def rotation_lines(settings):
        cron = settings['cron']
        plan = '每周五 03:00' if cron == DEFAULT_CRON else cron or '暂无'
        scheduled = '开启' if settings['cron_enabled'] else '关闭'
        delayed = '开启' if settings['after_query_enabled'] else '关闭'
        return [f'定时改密：{scheduled}（{plan}，{settings["timezone"] or "暂无"}）',
                f'查密后延时改密：{delayed}（{settings["delay_minutes"]} 分钟）']

    async def rotation(self, event, location, back, *, change=None):
        bot, target = event.appid, location.target
        revision = self.plugin.revision(bot)
        result = await self.plugin.rotation.switches(
            bot, target.key, change, allowed=lambda: self.allowed(event),
            guard=lambda conn: self.guard(conn, event, target, mutation=change is not None),
        )
        if result is None:
            raise TargetStateChangedError
        name, enabled, settings, digest = result
        lines = [name, *self.rotation_lines(settings)]
        rows = []
        if enabled and self.plugin.emergency.current(bot, event.group_id or None):
            for field, label in (('cron_enabled', '定时改密'), ('after_query_enabled', '查密后延时改密')):
                value = settings[field]
                rows.append([(('关闭' if value else '开启') + label, ('rotation_set', location, field, not value, digest))])
        rows.append([('返回', ('detail', location))])
        await self.show(event, '\n'.join(lines), rows, back, revision)

    async def offer_password(self, event, location, back):
        bot, target = event.appid, location.target
        plugin = self.plugin
        tasks = plugin.password_tasks
        revision = plugin.revision(bot)
        actor = 'qq:' + event.user_id
        if not plugin.password_change_ready(bot):
            await plugin.reply(event, '改密暂不可用')
            await self.detail(event, location, back)
            return

        def snapshot(conn, click):
            account = self.guard(conn, click, target, mutation=True)
            row = plugin.store._account_row(conn, bot, target.key)
            return account['name'], account_digest(row)

        async def state():
            try:
                return await plugin.store.atomic(lambda conn: snapshot(conn, event))
            except TargetStateChangedError:
                return None

        async def changed(click, **_kwargs):
            await self.changed(click, location, back)

        async def run(click, expected):
            def guard(conn):
                if snapshot(conn, click) != expected:
                    raise TargetStateChangedError

            def start_guard(conn, _submitting):
                try:
                    guard(conn)
                except TargetStateChangedError:
                    return False
                return True

            try:
                task = await tasks.select(bot, target.key, actor, guard=guard)
                if task['state'] == 'selected':
                    await tasks.confirm(bot, task['id'], actor, guard=guard, start_guard=start_guard, guard_account_scope=True)
            except (TargetStateChangedError, TaskError):
                await changed(click)
                return
            await self.detail(click, location, back)

        expected = await state()
        if expected is None:
            raise TargetStateChangedError
        name, _ = expected
        other_groups = set(target.groups) - {event.group_id}
        impact = '\n改密会影响其他开放群的查询。' if other_groups and (event.group_id or len(other_groups) > 1) else ''

        async def cancel(click):
            try:
                await self.detail(click, location, back)
            except TargetStateChangedError:
                await changed(click)

        await self.confirmations.offer(
            event, f'为 {name} 换一个随机密码？{impact}', label='单账号改密',
            state=state, run=run, expected_snapshot=expected, on_changed=changed,
            on_cancel=cancel,
            delivery_gate=lambda: self.allowed(event) and plugin.unchanged(bot, revision),
            fallback='可到后台「忍者必须死3」操作',
        )

    async def start_sync(self, event, location, back):
        target = location.target

        binding = self.binding(event)

        def guard(conn, click):
            if self.binding(click) != binding:
                raise TargetStateChangedError
            self.guard(conn, click, target, mutation=True)
            active = conn.execute(
                'SELECT 1 FROM ninja3_password_tasks WHERE bot=? AND account=? AND active=1',
                (click.appid, target.key),
            ).fetchone()
            if active:
                raise TargetStateChangedError

        async def return_to_detail(click):
            if self.binding(click) != binding or not self.allowed(click):
                return
            try:
                await self.detail(click, location, back)
            except TargetStateChangedError:
                await self.changed(click, location, back)

        await self.plugin.store.atomic(lambda conn: guard(conn, event))
        if self.sync_password is None:
            await self.plugin.reply(event, 'QQ 同步暂不可用，可在后台同步此账号')
            await return_to_detail(event)
            return
        await self.sync_password(event, target, guard=guard, back=return_to_detail)
