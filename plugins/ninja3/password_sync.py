"""Process-local QQ workflow for saving an already changed game password."""

import asyncio
import re
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from uuid import uuid4

from core.base.config import cfg
from core.base.distribution import SENSITIVE_INPUTS
from core.message.event import Event
from core.message.parsers.base import MessageUtils

from . import group_admin, service
from .owner_commands import TargetStateChangedError
from .storage import AccountLockedError

NINJA3_SYNC_OPERATION = 'ninja3.sync'
NINJA3_SYNC_PREFIX = SENSITIVE_INPUTS[NINJA3_SYNC_OPERATION]
LEADING_TEXT_MENTION = re.compile(r'^@[^\s]+\s+')
TTL = 300
SELECTION_EXPIRED = '同步已失效，请重新选择账号'
UPDATED = '密码记录已更新，没验证能否登录游戏。'
SHARED = '\n同步后，其他共享群也能查到新密码。'
CALLBACK = re.compile(r'n3:sync:([0-9a-f]{32}):(ok|no|[1-9][0-9]*)')
INPUT = re.compile(rf'{re.escape(NINJA3_SYNC_PREFIX)}[^\S\r\n]([^\r\n]{{1,4000}})')


@dataclass
class Session:
    expires: float
    authority: object
    targets: tuple
    token: str = field(default_factory=lambda: uuid4().hex)
    selected: tuple | None = None
    password: str | None = field(default=None, repr=False)
    timer: asyncio.TimerHandle | None = field(default=None, repr=False)
    plan: group_admin.AccountPlan | None = None
    guard: Callable[[sqlite3.Connection, Event], object] | None = None
    back: Callable[[Event], Awaitable[object]] | None = None


class PasswordSync:
    def __init__(self, plugin):
        self.plugin = plugin
        self.sessions = {}

    @staticmethod
    def context(event):
        return event.appid, event.group_id, event.raw_user_id

    def admitted(self, event):
        bot, group, actor = self.context(event)
        return (
            bool(actor) and self.plugin.active and self.plugin.plugin_available(bot)
            and not event.is_channel and not event.is_bot
            and ((group and event.is_group) or (not group and event.is_direct))
            and not group_admin.blocked(bot, group, actor)
            and (not cfg.get_bot_setting(bot, 'maintenance.enabled', False) or self.plugin.is_owner(event))
        )

    async def authority(self, event):
        if not self.admitted(event):
            raise service.BusinessError('当前无同步密码权限', 403)
        bot, group, actor = self.context(event)
        owner = self.plugin.is_owner(event)
        if not group:
            if not owner:
                raise service.BusinessError('私聊同步密码仅主人可用', 403)
            return ('private',), lambda: self.admitted(event) and self.plugin.is_owner(event)
        if (bot, group) in self.plugin.departed_groups:
            raise service.BusinessError('机器人已离开本群', 403)
        stamp = None if owner else await self.plugin.group_admin.authorize(bot, group, actor, 'sync')
        source, group_proof, members = await self.plugin.group_admin.verified(bot, group)
        member = members.get(actor)
        if not member or not group_admin.present(member):
            raise service.BusinessError('当前无法确认发起人在群', 403)
        group_key, member_key = (bot, group), (bot, group, actor)
        departures = self.plugin.group_departures.get(group_key), self.plugin.member_departures.get(member_key)
        module = self.plugin.access_provider()

        def current():
            return (
                self.admitted(event) and self.plugin.is_owner(event) == owner
                and module is not None and module.active and self.plugin.access_provider() is module
                and module.group_state() is source
                and self.plugin.group_admin.source is source and source.fact_current(group_proof) and source.fact_current(member)
                and group_key not in self.plugin.departed_groups
                and departures == (self.plugin.group_departures.get(group_key), self.plugin.member_departures.get(member_key))
            )

        return (stamp, source, member['member']['cycle'], departures), current

    def drop(self, key, session):
        if self.sessions.get(key) is session:
            del self.sessions[key]
        session.password = None
        if session.timer:
            session.timer.cancel()

    def invalidate(self, *, bot=None, group=None, actor=None, admin_only=False):
        for key, session in tuple(self.sessions.items()):
            if (
                (bot is None or key[0] == bot) and (group is None or key[1] == group)
                and (actor is None or key[2] == actor)
                and (not admin_only or isinstance(session.authority[0], group_admin.Authority))
            ):
                self.drop(key, session)

    def put(self, key, session):
        if old := self.sessions.get(key):
            self.drop(key, old)
        self.sessions[key] = session
        session.timer = asyncio.get_running_loop().call_later(TTL, self.drop, key, session)

    def live(self, key, session):
        return self.sessions.get(key) is session and self.plugin.clock() < session.expires

    def button(self, event, session, text, action):
        return {
            'text': text[:20], 'type': 1, 'data': f'n3:sync:{session.token}:{action}',
            **({'list': [event.raw_user_id]} if event.group_id else {}),
        }

    async def card(self, event, session, prompt, actions, current):
        key = self.context(event)
        buttons = [self.button(event, session, label, action) for label, action in actions]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        token = session.token

        def gate():
            return self.live(key, session) and session.token == token and current()

        if cfg.get_bot_setting(event.appid, 'message.use_markdown', True) and len(rows) <= 5:
            outcome = await self.plugin.reply(event, prompt, buttons=rows, gate=gate)
            if outcome != 'failed':
                return
        options = '\n'.join(f'{label}：忍3同步操作 {token} {action}' for label, action in actions)
        await self.plugin.reply(event, f'{prompt}\n{options}', msg_type=0, gate=gate)

    async def open(self, event, *, account_id=None, name=None, plan=None, guard=None, back=None):
        """Menu entry point. A trusted account ID or an exact name skips the directory."""
        key = self.context(event)
        bot, group, _ = key
        try:
            async with self.plugin.lock:
                revision = self.plugin.revision(bot)
                authority, allowed = await self.authority(event)
                if plan is not None:
                    account_id = plan.targets[0].id
                targets = tuple(
                    (key, label, version, bool(groups - {group} if group else groups))
                    for key, label, enabled, version, groups in await self.plugin.store._sync_targets(bot)
                    if not group or (enabled and group in groups)
                )
                if account_id is not None or name is not None:
                    targets = tuple(row for row in targets if (row[0] == account_id if account_id is not None else row[1] == name))
                if not targets or not allowed():
                    raise AccountLockedError
                session = Session(self.plugin.clock() + TTL, authority, targets, plan=plan, guard=guard, back=back)
                if account_id is not None or name is not None:
                    session.selected = targets[0]
                    await self.bind_plan(event, session)
                    await self.check_target(event, session)
                    plan_gate = await self.plan_gate(event, session)
                    if not allowed() or (plan_gate is not None and not plan_gate()):
                        raise AccountLockedError
                self.put(key, session)
            def current():
                return allowed() and self.plugin.unchanged(bot, revision)

            if session.selected:
                await self.prompt(event, session, current)
            else:
                await self.card(event, session, '请选择要同步密码的账号', [
                    *((row[1], str(index)) for index, row in enumerate(targets, 1)), ('取消', 'no'),
                ], current)
        except (service.BusinessError, AccountLockedError, TargetStateChangedError):
            await self.plugin.reply(event, '当前无可同步的账号，请检查权限或重新选择')
        except (RuntimeError, sqlite3.Error, OSError, ValueError):
            await self.plugin.reply(event, '同步密码暂不可用，请稍后重新选择')

    async def prompt(self, event, session, current):
        warning = '\n群里所有人都能看到你发的密码。' if event.group_id else ''
        shared = SHARED if session.selected[3] else ''
        mention = self.plugin.mention(event.appid) + ' ' if event.group_id else ''
        await self.card(
            event, session, f'同步密码 · {session.selected[1]}{warning}{shared}\n5 分钟内发「{mention}同步口令 <当前密码>」',
            [('取消', 'no')], current,
        )

    async def bind_plan(self, event, session):
        stamp = session.authority[0]
        if isinstance(stamp, group_admin.Authority) and session.plan is None:
            session.plan = await self.plugin.group_admin.plan(*self.context(event), 'sync', ids=(session.selected[0],))
        if session.plan is not None and session.plan.authority != stamp:
            raise TargetStateChangedError

    async def plan_gate(self, event, session):
        if session.plan is None:
            return None
        bot, group, actor = self.context(event)
        return await self.plugin.group_admin.revalidate_plan(session.plan, bot=bot, group=group, actor=actor, permission='sync')

    async def checked(self, event, session):
        key = self.context(event)
        current, allowed = await self.authority(event)
        plan_gate = await self.plan_gate(event, session)
        if current != session.authority or not self.live(key, session) or not allowed() or (plan_gate is not None and not plan_gate()):
            raise AccountLockedError
        return allowed, plan_gate

    async def check_target(self, event, session):
        bot, group, _ = self.context(event)
        selected = session.selected
        if session.guard is not None:
            await self.plugin.store.atomic(lambda conn: session.guard(conn, event))
        if not any(
            row[0] == selected[0] and row[3] == selected[2] and (not group or (row[2] and group in row[4]))
            for row in await self.plugin.store._sync_targets(bot)
        ):
            raise AccountLockedError

    async def input(self, event):
        key = self.context(event)
        if not self.admitted(event) or event.event_type not in {'C2C_MESSAGE_CREATE', 'GROUP_AT_MESSAGE_CREATE', 'GROUP_MESSAGE_CREATE'}:
            return False
        raw = getattr(event, 'raw_content', '') or event.content or ''
        raw = raw.lstrip()
        if event.group_id:
            if event.is_at_other_bot or event.is_at_other_user or event.is_at_all:
                return False
            if not (event.event_type == 'GROUP_AT_MESSAGE_CREATE' or event.is_at_self):
                return False
            raw = MessageUtils._AT_PATTERN.sub('', raw, count=1).lstrip() if MessageUtils._AT_PATTERN.match(raw) else raw
            raw = LEADING_TEXT_MENTION.sub('', raw, count=1)
        match = INPUT.fullmatch(raw.removeprefix('/'))
        session = None
        try:
            async with self.plugin.lock:
                session = self.sessions.get(key)
                if session is None or not session.selected:
                    raise AccountLockedError
                revision = self.plugin.revision(event.appid)
                allowed, plan_gate = await self.checked(event, session)
                await self.check_target(event, session)
                if not allowed() or (plan_gate is not None and not plan_gate()) or not self.live(key, session):
                    raise AccountLockedError
                if not match or not match[1].strip():
                    message = '请发送：' + (self.plugin.mention(event.appid) + ' ' if event.group_id else '') + '同步口令 <当前密码>'
                elif session.password is not None:
                    message = '已有待确认的输入，请使用确认同步或取消'
                else:
                    session.password = match[1]
                    session.token = uuid4().hex
                    message = None
            if message:
                await self.plugin.reply(event, message)
                return False
            shared = '\n影响 1 个共享账号，其他群也能查到新密码。' if session.selected[3] else ''
            await self.card(
                event, session, f'同步「{session.selected[1]}」的密码？\n只更新机器人的记录，不会改游戏密码或验证登录。{shared}',
                [('确认同步', 'ok'), ('取消', 'no')],
                lambda: allowed() and self.plugin.unchanged(event.appid, revision),
            )
            return True
        except (service.BusinessError, AccountLockedError, TargetStateChangedError, RuntimeError, sqlite3.Error, OSError, ValueError):
            if session is not None:
                self.drop(key, session)
            await self.plugin.reply(event, SELECTION_EXPIRED)
            return False

    async def action(self, event, token, action):
        key = self.context(event)
        bot, group, _ = key
        if not self.admitted(event):
            return
        session = self.sessions.get(key)
        selected = None
        completed = False
        if not session or session.token != token:
            await self.plugin.reply(event, SELECTION_EXPIRED)
            return
        try:
            async with self.plugin.lock:
                if not self.live(key, session) or session.token != token:
                    raise AccountLockedError
                if action == 'no':
                    self.drop(key, session)
                    message = '已取消'
                    completed = True
                else:
                    revision = self.plugin.revision(bot)
                    allowed, plan_gate = await self.checked(event, session)
                    if action == 'ok' and session.selected and session.password is not None:
                        account, _, expected, _ = session.selected
                        password = session.password
                        self.drop(key, session)
                        await self.plugin.sync_local_password(
                            bot, account, password, expected_target=expected, group=group,
                            allowed=lambda: (
                                self.plugin.clock() < session.expires and allowed()
                                and (plan_gate is None or plan_gate(during_write=True))
                            ),
                            guard=(lambda conn: session.guard(conn, event)) if session.guard is not None else None,
                        )
                        message = f'{session.selected[1]}的{UPDATED}'
                        completed = True
                    elif session.selected is None and action.isascii() and action.isdecimal() and len(action) <= 8 and 1 <= int(action) <= len(session.targets):
                        selected = Session(
                            self.plugin.clock() + TTL, session.authority, (),
                            selected=session.targets[int(action) - 1], guard=session.guard, back=session.back,
                        )
                        await self.bind_plan(event, selected)
                        await self.check_target(event, selected)
                        selection_gate = await self.plan_gate(event, selected)
                        if not allowed() or (selection_gate is not None and not selection_gate()) or not self.live(key, session):
                            raise AccountLockedError
                        self.put(key, selected)
                        message = None
                    else:
                        raise AccountLockedError
            if selected:
                await self.prompt(event, selected, lambda: allowed() and self.plugin.unchanged(bot, revision))
                return
        except (service.BusinessError, AccountLockedError, TargetStateChangedError):
            if session.token == token:
                self.drop(key, session)
            message = SELECTION_EXPIRED
        except (RuntimeError, sqlite3.Error, OSError, ValueError):
            if session.token == token:
                self.drop(key, session)
            message = '无法确认是否已保存，请检查后再重新发起'
        await self.plugin.reply(event, message)
        if completed and session.back is not None:
            await session.back(event)
