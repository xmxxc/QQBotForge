"""Admin confirmation cards must cancel only their own pending password selection."""

import asyncio
import sqlite3

import pytest
from account_host import account_host as account_host  # noqa: F401
from cryptography.fernet import Fernet
from test_access_control import access_host as access_host  # noqa: F401
from test_ninja3 import ninja as ninja  # noqa: F401
from test_ninja3_group_admin import BOT, FIRST, SECOND, click, role
from test_ninja3_group_admin import configured as configured  # noqa: F401
from test_owner_menu import button

from plugins.ninja3.password_protocol import ChangeResult, ErrorCode, RemoteStatus, Stage


@pytest.fixture(params=['批量改密', '单账号改密'])
async def rotation(request, configured, tmp_path):
    h = configured
    p = h.ninja()
    await role(h)
    await role(h, SECOND)
    await h.setup(name='账号B')
    key = tmp_path / 'admin-intents.key'
    key.write_bytes(Fernet.generate_key())
    key.chmod(0o600)
    p.password_tasks.cipher = type(p.password_tasks.cipher)(str(key))
    label = request.param
    jobs = p.password_batches if label == '批量改密' else p.password_tasks

    async def offer():
        await h.say('', user=FIRST)
        await click(h, button(h, label), user=FIRST)
        await click(h, button(h, '本群全部' if label == '批量改密' else '账号A'), user=FIRST)
        return button(h, '确认'), button(h, '取消')

    return h, label, jobs, offer


async def test_admin_cancel_persists_before_receipt_and_reselection(rotation, monkeypatch):
    h, label, jobs, offer = rotation
    confirm, cancel = await offer()
    other_confirm, _ = await offer()
    (job,) = await jobs.list(BOT)
    assert '失效' in str(await click(h, cancel, user=SECOND))
    assert '失效' in str(await click(h, cancel, user=FIRST, group='group-b'))
    assert (await jobs.get(BOT, job['id']))['state'] == 'selected'

    reply = h.ninja().reply

    async def checked_reply(event, text, **kwargs):
        if text == f'已取消{label}':
            saved = await jobs.get(BOT, job['id'])
            assert saved['state'] == 'cancelled' and saved['cancel_requested']
            if label == '批量改密':
                assert saved['counts'] == {'not_started': 2}
        return await reply(event, text, **kwargs)

    monkeypatch.setattr(h.ninja(), 'reply', checked_reply)
    assert f'已取消{label}' in str(await click(h, cancel, user=FIRST))
    assert '失效' in str(await click(h, confirm, user=FIRST))
    await offer()
    assert '状态已变化' in str(await click(h, other_confirm, user=FIRST))
    old, new = await jobs.list(BOT)
    assert old['state'] == 'cancelled' and old['id'] != new['id']
    assert new['state'] == 'selected'
    assert not h.ninja().password_tasks.workers and not h.ninja().password_batches.runners


async def test_admin_cancel_losing_claim_does_not_stop_running_job(rotation):
    h, label, jobs, offer = rotation
    p = h.ninja()
    ready, release = asyncio.Event(), asyncio.Event()

    async def change(values, *, before_submit):
        ready.set()
        await release.wait()
        await before_submit()
        return ChangeResult(Stage.SUBMIT, RemoteStatus.REPORTED_SUCCESS, ErrorCode.NONE)

    p.password_tasks.protocol = change
    _, cancel = await offer()
    confirm, _ = await offer()
    await click(h, confirm, user=FIRST)
    try:
        await asyncio.wait_for(ready.wait(), timeout=5)
        assert f'已取消{label}' not in str(await click(h, cancel, user=FIRST))
        (job,) = await jobs.list(BOT)
        assert not job['cancel_requested']
    finally:
        release.set()
        await asyncio.gather(*p.password_batches.runners.values(), *p.password_tasks.workers.values())
    (job,) = await jobs.list(BOT)
    assert job['state'] == ('finished' if label == '批量改密' else 'completed')


async def test_admin_cancel_write_failure_never_claims_success(rotation, monkeypatch):
    h, label, jobs, offer = rotation
    _, cancel = await offer()

    save = jobs._save

    def fail(*args):
        save(*args)
        raise sqlite3.OperationalError

    monkeypatch.setattr(jobs, '_save', fail)
    reply = str(await click(h, cancel, user=FIRST))
    assert f'已取消{label}' not in reply and '取消未完成' in reply
    (job,) = await jobs.list(BOT)
    assert job['state'] == 'selected'
