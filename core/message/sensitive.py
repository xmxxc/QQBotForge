"""Match incoming sensitive messages and references before general dispatch."""

import re
from dataclasses import dataclass
from enum import Enum

from core.base.config import cfg
from core.base.distribution import SENSITIVE_INPUTS
from core.base.sensitive import REDACTED_MESSAGE
from core.message.parsers.base import MessageUtils
from core.message.reference import element_reference_ids, explicit_reference_ids, reference_elements, scene_reference_ids

_LEADING_MENTION = re.compile(r'^@[^\s]+\s+')
_OPERATION = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}')


class ProtectedReference(Enum):
    MATCH = 'reference'


@dataclass(frozen=True, slots=True)
class SensitiveInput:
    operation: str


@dataclass(frozen=True, slots=True)
class SensitiveEcho:
    """在途敏感发送的回显：正文即敏感内容，整体脱敏且不进入任何处理器。"""


def valid_operation(operation):
    return isinstance(operation, str) and _OPERATION.fullmatch(operation) is not None


def _payload_layers(event):
    raw = event.raw if isinstance(event.raw, dict) else {}
    data = raw.get('d')
    data = data if isinstance(data, dict) else raw
    return (data,) if data is raw else (data, raw)


def _reference_previews(event):
    """共享的引用预览遍历：引用元素与 message_reference 的可变字典，分类与脱敏共用。"""
    for layer in _payload_layers(event):
        for element in reference_elements(layer):
            if isinstance(element, dict):
                yield element
        reference = layer.get('message_reference')
        if isinstance(reference, dict):
            yield reference


def _echo_target(event):
    if event.is_group:
        return ('groups', event.group_id or '')
    if event.is_direct:
        return ('users', event.raw_user_id or event.user_id or '')
    if event.is_channel:
        return ('channels', event.channel_id or '')
    return ('', '')


def _has_pending_sensitive_send(log_service, text):
    if not isinstance(text, str) or not text or log_service is None:
        return False
    if getattr(type(log_service), 'has_pending_sensitive_send', None) is None:
        return False
    return bool(log_service.has_pending_sensitive_send(text))


def _has_pending_sensitive_echo(log_service, event, text):
    if not isinstance(text, str) or not text or log_service is None or not event.is_bot:
        return False
    if getattr(type(log_service), 'has_pending_sensitive_echo', None) is None:
        return False
    return bool(log_service.has_pending_sensitive_echo(text, _echo_target(event)))


def _match_input(content, rules):
    if not isinstance(content, str):
        return ''
    text = MessageUtils.sanitize_content(content)
    # Distribution rules also apply before plugins load and while they are disabled.
    if SENSITIVE_INPUTS:
        command = _LEADING_MENTION.sub('', text, count=1).removeprefix('/')
        match = _match_prefix(command, SENSITIVE_INPUTS)
        if match:
            return match
    return _match_prefix(text, rules)


def _match_prefix(text, rules):
    if not isinstance(rules, dict):
        return ''
    matches = [
        (len(prefix.strip()), operation)
        for operation, prefix in rules.items()
        if valid_operation(operation) and isinstance(prefix, str) and prefix.strip()
        and text.startswith(prefix.strip())
    ]
    return max(matches, default=(0, ''))[1]


def classify_message(event, log_service):
    rules = cfg.get('settings', 'message.sensitive_inputs', {}) if cfg._ready else {}
    operation = _match_input(event.content, rules)
    if operation:
        return SensitiveInput(operation)

    ids = set()
    for layer in _payload_layers(event):
        ids.update(explicit_reference_ids(layer))
        ids.update(scene_reference_ids(layer.get('message_scene')))
    previews = list(_reference_previews(event))
    ids.update(ref for element in previews for ref in element_reference_ids(element))
    ids.update(scene_reference_ids(event.message_scene))

    own_ids = set()
    if event.is_bot:
        own_ids.update(ref for ref in (event.message_id, event.message_reference_id) if isinstance(ref, str) and ref)

    # 机器人消息自身已登记的身份（发送 ID/回执引用）应整体脱敏，而非只改引用快照。
    if _has_pending_sensitive_echo(log_service, event, event.content):
        return SensitiveEcho()
    if own_ids and log_service is not None and log_service.has_sensitive_reference(own_ids):
        return SensitiveEcho()

    if (
        any(_match_input(item.get('content'), rules) for item in previews)
        or any(_has_pending_sensitive_send(log_service, item.get('content')) for item in previews)
        or (ids and log_service is not None and log_service.has_sensitive_reference(ids))
    ):
        return ProtectedReference.MATCH
    return None


def redact_reference_snapshot(event):
    """就地脱敏引用快照：引用正文替换为 REDACTED_MESSAGE，保留独立的新正文。"""
    for preview in _reference_previews(event):
        if preview.get('content'):
            preview['content'] = REDACTED_MESSAGE
    return event.raw
