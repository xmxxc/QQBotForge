"""消息发送日志与失败处理 Mixin"""

import contextlib
import contextvars
import json

from core.base.config import cfg
from core.base.logger import FRAMEWORK, now_str, report_error_raw
from core.base.sensitive import REDACTED_MESSAGE, protect_message, sensitive_actor, sensitive_audit
from core.message._http import _IGNORE_ERROR_CODES, MSG_TYPE_MEDIA, _is_rate_limited, _is_send_check_blocked, _is_violation
from core.message.event import Event
from core.message.response import extract_message_id, extract_reference_id
from core.message.template import tpl
from core.module.hook import get_hook_manager as _get_hooks

# 发送失败处理上下文: None=不在链路内, 否则 {'failed': bool} 记录链路内是否再失败 (切断递归)
_failure_ctx = contextvars.ContextVar('_failure_ctx', default=None)


def _sensitive_payload_text(payload):
    """从发送载荷提取正文，用于在途敏感发送的正文匹配。"""
    if not isinstance(payload, dict):
        return ''
    md = payload.get('markdown')
    if isinstance(md, dict) and md.get('content'):
        return md['content']
    return payload.get('content') or payload.get('content_raw') or ''


def _endpoint_target(endpoint):
    """从发送端点提取目标会话 (kind, id)，用于可信回显匹配。"""
    target_kind, _, target_path = endpoint.removeprefix('/v2/').strip('/').partition('/')
    target_id = target_path.partition('/')[0]
    return target_kind, target_id


class _SenderLogMixin:
    """发送日志记录 / 错误上报 / 失败补救 (由 MessageSender 继承)"""

    __slots__ = ()

    def _store_raw(self):
        """record_raw_message 关闭时不记录原始响应, 大幅减少日志体积"""
        return cfg.get('settings', 'logging.record_raw_message', True)

    def _report_send_error(self, content, data=None, payload=None):
        """发送链路统一错误写入入口 (错误数据库): 发送失败/限频补发/网络重试共用"""
        report_error_raw(
            FRAMEWORK,
            '消息发送',
            content=content,
            tb=json.dumps(data, ensure_ascii=False, default=str) if data else '',
            context=json.dumps(payload, ensure_ascii=False, default=str) if payload is not None else '',
            appid=self._appid,
        )

    def _log_push(self, endpoint, payload, content, resp_data=None):
        """主动推送成功后的日志记录"""
        parts = endpoint.strip('/').split('/')
        group_id = user_id = ''
        if len(parts) >= 3:
            if parts[1] == 'groups':
                group_id = parts[2]
            elif parts[1] == 'users':
                user_id = parts[2]
        text = self._extract_log_text(payload, content)
        raw_msg = json.dumps(payload, ensure_ascii=False, default=str) if self._store_raw() else ''
        msg_id = extract_message_id(resp_data)
        ref_id = extract_reference_id(resp_data)
        self._emit_log(
            text,
            user_id,
            group_id,
            raw_msg,
            'proactive',
            message_id=msg_id,
            reference_id=ref_id,
            context=resp_data if resp_data is not None and self._store_raw() else '',
        )

    def _extract_log_text(self, payload, content, media_label=''):
        """从 payload 提取日志显示文本"""
        md = payload.get('markdown')
        text = (
            (md.get('content', '') if md else None)
            or content
            or payload.get('content', '')
            or payload.get('content_raw', '')
            or ''
        )
        if payload.get('msg_type') == MSG_TYPE_MEDIA:
            label = media_label or '[media]'
            text = f'{label} {text}'.rstrip() if text else label
        kb = payload.get('keyboard')
        if kb:
            try:
                rows = kb.get('content', {}).get('rows', [])
                labels = [b.get('render_data', {}).get('label', '?') for r in rows for b in r.get('buttons', [])]
                text += '\n[keyboard] ' + ' | '.join(labels)
            except (AttributeError, TypeError):
                pass
        return text

    def _emit_log(
        self,
        text,
        user_id,
        group_id,
        raw_msg,
        log_type='proactive',
        plugin_name='',
        message_id='',
        reference_id='',
        context=None,
    ):
        """推送到 Web 面板 + 持久化到数据库"""
        if self._web_log_cb:
            with contextlib.suppress(Exception):
                self._web_log_cb(
                    'message',
                    {
                        'appid': self._appid,
                        'bot_name': self._bot_name or self._appid,
                        'bot_qq': self._bot_qq or '',
                        'user_id': user_id,
                        'group_id': group_id,
                        'content': text,
                        'is_bot': True,
                        'direction': 'send',
                        'message_id': message_id,
                        'reference_id': reference_id,
                        'raw_message': raw_msg,
                        'plugin_name': plugin_name or log_type,
                    },
                )
        if self._log_service:
            with contextlib.suppress(Exception):
                self._log_service.add_sync(
                    'message',
                    {
                        'message_id': message_id,
                        'reference_id': reference_id,
                        'user_id': user_id,
                        'group_id': group_id,
                        'content': text,
                        'raw_message': raw_msg,
                        'direction': 'send',
                        'plugin_name': plugin_name or log_type,
                        'context': context if context is not None else '',
                    },
                )

    async def _send_sensitive(self, endpoint, payload, send_check, *, operation, actor_id='', event=None):
        actor_id = actor_id or (getattr(event, 'user_id', '') or '') or sensitive_actor.get() or self._appid
        # 发送前登记在途正文，确认前的回显/引用同样受保护。
        pending_text = _sensitive_payload_text(payload)
        target = _endpoint_target(endpoint)
        if self._log_service is not None and pending_text:
            self._log_service.remember_sensitive_send(pending_text, target)
        try:
            # 仍使用原 HTTP 发送、重试与发送前检查。通用 hook 和错误模板无法看到敏感载荷。
            try:
                with protect_message(str(actor_id)):
                    success, data = await self._post_message(endpoint, payload, send_check)
            except Exception:
                self._record_sensitive_send(endpoint, operation, actor_id, 'failure', event=event)
            else:
                status = 'success' if success else 'blocked' if _is_send_check_blocked(data) else 'failure'
                self._record_sensitive_send(endpoint, operation, actor_id, status, data, event)
                return success, data
            raise RuntimeError('敏感消息发送异常')
        finally:
            if self._log_service is not None and pending_text:
                self._log_service.forget_sensitive_send(pending_text, target)

    def _record_sensitive_send(self, endpoint, operation, actor_id, status, data=None, event=None):
        target_kind, target_id = _endpoint_target(endpoint)
        context = sensitive_audit(operation, status, actor_id=actor_id, target_type=target_kind, target_id=target_id)
        if status == 'success':
            msg_id = extract_message_id(data)
            ref_id = extract_reference_id(data)
            if self._log_service:
                self._log_service.remember_sensitive_references(msg_id, ref_id)
            # 复用既有发送日志路径，仅提供脱敏正文、空原始报文与审计元数据。
            self._emit_log(
                REDACTED_MESSAGE,
                getattr(event, 'user_id', '') or (target_id if target_kind == 'users' else ''),
                target_id if target_kind == 'groups' else '',
                '',
                'reply' if operation == 'reply' else 'proactive',
                getattr(event, '_reply_plugin_name', '') or 'framework',
                message_id=msg_id,
                reference_id=ref_id,
                context=context,
            )
            return
        if status == 'blocked':
            # send_check 拦截不是错误：审计走 framework 非错误路径，不进错误库与实时错误推送。
            kind = 'framework'
            row = {'timestamp': now_str(), 'content': json.dumps(context, ensure_ascii=False), 'level': 'INFO'}
        else:
            # 失败记录进错误日志，避免被算成已投递消息。
            kind = 'error'
            row = {
                'timestamp': now_str(), 'appid': self._appid, 'module_type': FRAMEWORK,
                'module_name': '消息发送', 'source': '消息发送', 'content': REDACTED_MESSAGE,
                'traceback': '', 'context': context,
            }
        if self._log_service:
            with contextlib.suppress(Exception):
                self._log_service.add_sync(kind, row)
        if self._web_log_cb:
            with contextlib.suppress(Exception):
                self._web_log_cb(kind, {'appid': self._appid, 'bot_name': self._bot_name, 'bot_qq': self._bot_qq, **row})

    async def _allow_sensitive_reply(self, endpoint, payload, event):
        hooks = _get_hooks()
        if not hooks.has('before_send'):
            return True
        # 仅传递路由与权限元信息，避免事件正文、引用、原始报文和载荷透传。
        safe_event = Event()
        for field in (
            'appid', 'event_id', 'event_type', 'message_id', 'user_id', 'raw_user_id',
            'group_id', 'guild_id', 'channel_id', 'is_group', 'is_direct', 'is_channel',
            'is_bot', 'member_role', 'bot_member_role', 'is_at_self',
        ):
            setattr(safe_event, field, getattr(event, field, getattr(safe_event, field)))
        safe_event.content = safe_event.raw_content = REDACTED_MESSAGE
        msg_type = payload.get('msg_type')
        return await hooks.pipeline('before_send', {
            'endpoint': endpoint,
            'payload': {'msg_type': msg_type if type(msg_type) is int else None, 'content': REDACTED_MESSAGE},
            'event': safe_event,
            'content': REDACTED_MESSAGE,
            'appid': self._appid,
            'sensitive': True,
        }) is not None

    async def _send_with_error_handling(self, endpoint, payload, event, content=None, *, media_label='', send_check=None, sensitive=False):
        if sensitive or getattr(event, 'is_sensitive', False) or sensitive_actor.get() is not None:
            if not await self._allow_sensitive_reply(endpoint, payload, event):
                actor_id = getattr(event, 'user_id', '') or sensitive_actor.get() or self._appid
                self._record_sensitive_send(endpoint, 'reply', actor_id, 'blocked', event=event)
                return False, None
            success, data = await self._send_sensitive(endpoint, payload, send_check, operation='reply', event=event)
            if not success and isinstance(data, dict) and data.get('code') in _IGNORE_ERROR_CODES:
                return False, None
            return success, data
        # before_send hook (管道模式, 可修改/拦截)
        hooks = _get_hooks()
        if hooks.has('before_send'):
            hook_data = {
                'endpoint': endpoint,
                'payload': payload,
                'event': event,
                'content': content,
                'appid': self._appid,
            }
            hook_data = await hooks.pipeline('before_send', hook_data)
            if hook_data is None:
                return False, None
            payload = hook_data.get('payload', payload)
            content = hook_data.get('content', content)

        success, data = await self._post_message(endpoint, payload, send_check)
        if not success:
            if _is_send_check_blocked(data):
                return False, data  # 调用方检查拦截: 不补救/不回发模板/不记录载荷
            code = data.get('code') if isinstance(data, dict) else None
            if code in _IGNORE_ERROR_CODES:
                return False, None
            # 违规拦截: 先给插件机会重发其他内容, 补救成功则不写报错日志
            remedied = await self._handle_send_failure(endpoint, data, event)
            if not (_is_violation(data) and remedied):
                raw_event = getattr(event, 'raw', None)
                self._report_send_error(
                    json.dumps(raw_event, ensure_ascii=False, default=str) if raw_event else (getattr(event, 'content', '') or ''),
                    data,
                    payload,
                )
            return False, data

        self._log_sent(payload, event, content, media_label, data)

        # after_send hook (广播)
        if hooks.has('after_send'):
            await hooks.emit(
                'after_send',
                {
                    'success': True,
                    'data': data,
                    'payload': payload,
                    'event': event,
                    'appid': self._appid,
                },
            )
        return True, data

    async def _handle_send_failure(self, endpoint, data, event=None):
        """发送失败处理: 先回传 send_failed 钩子补救, 未处理或补救也失败时回发 api_error 模板; 返回插件补救是否成功"""
        ctx = _failure_ctx.get()
        if ctx is not None:
            ctx['failed'] = True
            return False
        code = data.get('code', '') if isinstance(data, dict) else ''
        message = data.get('message', '') if isinstance(data, dict) else str(data)
        ctx = {'failed': False}
        token = _failure_ctx.set(ctx)
        try:
            hooks = _get_hooks()
            if hooks.has('send_failed'):
                handled = await hooks.pipeline('send_failed', {
                    'endpoint': endpoint, 'data': data, 'event': event,
                    'appid': self._appid, 'code': code, 'message': message,
                }) is None
                if handled and not ctx['failed']:
                    return True  # 插件已处理且补救成功, 不发模板
            if _is_rate_limited(data):
                return False  # 限频错误不回发报错模板 (再发模板只会加剧限频)
            if str(code) == '-1':
                return False  # 网络异常已在请求层自动重试, 不再回发报错模板
            if not cfg.get_bot_setting(self._appid, 'message.send_error_response', True):
                return False
            if tpl.get_raw('api_error', self._appid) is None:
                return False
            content, buttons = tpl.render_error(
                error_code=code, error_message=message, appid=self._appid,
                user_id=getattr(event, 'user_id', '') or '',
                group_id=getattr(event, 'group_id', '') or '',
            )
            if not content:
                return False
            payload = self._build_payload(event, content, buttons, None, None) if event is not None else self._build_core_payload(content, buttons, None, None)
            with contextlib.suppress(Exception):
                await self.post_json(endpoint, payload)
            return False  # api_error 模板只是提示, 不算补救成功
        finally:
            _failure_ctx.reset(token)

    def _log_sent(self, payload, event, content, media_label='', resp_data=None):
        """发送成功后的日志记录 (Web面板 + 持久化)"""
        reply_log_cb = getattr(event, '_reply_log_cb', None) or self._reply_log_cb
        plugin_name = getattr(event, '_reply_plugin_name', '') or self._reply_plugin_name
        text = self._extract_log_text(payload, content, media_label)
        user_id = getattr(event, 'user_id', '') or ''
        group_id = getattr(event, 'group_id', '') or ''
        raw_msg = json.dumps(payload, ensure_ascii=False, default=str) if self._store_raw() else ''
        msg_id = extract_message_id(resp_data)
        ref_id = extract_reference_id(resp_data)
        if reply_log_cb:
            try:
                reply_log_cb(
                    text,
                    user_id,
                    group_id,
                    raw_msg,
                    msg_id,
                    resp_data if resp_data is not None else '',
                    reference_id=ref_id,
                )
            except TypeError:
                with contextlib.suppress(Exception):
                    reply_log_cb(text, user_id, group_id, raw_msg, msg_id, resp_data if resp_data is not None else '')
        # 无论是否有 reply_log_cb, 都推送到 Web 面板实时日志
        if reply_log_cb and self._web_log_cb:
            with contextlib.suppress(Exception):
                self._web_log_cb(
                    'message',
                    {
                        'appid': self._appid,
                        'bot_name': self._bot_name or self._appid,
                        'bot_qq': self._bot_qq or '',
                        'user_id': user_id,
                        'group_id': group_id,
                        'content': text,
                        'is_bot': True,
                        'direction': 'send',
                        'message_id': msg_id,
                        'reference_id': ref_id,
                        'raw_message': raw_msg,
                        'plugin_name': plugin_name or 'framework',
                    },
                )
        elif not reply_log_cb:
            self._emit_log(
                text,
                user_id,
                group_id,
                raw_msg,
                'template',
                plugin_name or 'framework',
                message_id=msg_id,
                reference_id=ref_id,
                context=resp_data if resp_data is not None and self._store_raw() else '',
            )
