"""Task-local protection for code that handles sensitive message bodies."""

from contextlib import contextmanager
from contextvars import ContextVar

REDACTED_MESSAGE = '[敏感消息]'
sensitive_actor: ContextVar[str | None] = ContextVar('sensitive_actor', default=None)


@contextmanager
def protect_message(actor_id=''):
    token = sensitive_actor.set(actor_id)
    try:
        yield
    finally:
        sensitive_actor.reset(token)


def sensitive_audit(operation, status, **metadata):
    return {'sensitive': {'operation': operation, 'status': status, **metadata}}
