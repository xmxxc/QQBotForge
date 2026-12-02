"""Scheduled sync proposals use only GitHub's PR API, without pushing branches."""

import importlib.util
import io
from pathlib import Path
from urllib.error import HTTPError

import pytest

SCRIPT = Path(__file__).parents[1] / '.github/scripts/sync-upstream.py'


def load_script():
    spec = importlib.util.spec_from_file_location('upstream_sync', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


UPSTREAM_SHA = 'a' * 40
BASE_SHA = 'b' * 40
FORK = 'xmxxc/QQBotForge'
UPSTREAM = 'ElainaCore/ElainaBot_v2'
ROOT = '/repos/xmxxc/QQBotForge'
MIRROR = 'sync/upstream-' + UPSTREAM_SHA
CROSS_QUERY = f'{ROOT}/pulls?state=open&base=main&head=ElainaCore%3Amain'
MIRROR_QUERY = f'{ROOT}/pulls?state=open&base=main&head=xmxxc%3Async%2Fupstream-{UPSTREAM_SHA}'


def pull(repo=UPSTREAM, ref='main', *, conflict=False, head_sha=UPSTREAM_SHA):
    return {
        'number': 42,
        'state': 'open',
        'mergeable': not conflict,
        'head': {'repo': {'full_name': repo}, 'ref': ref, 'sha': head_sha},
        'base': {'repo': {'full_name': FORK}, 'ref': 'main', 'sha': BASE_SHA},
    }


def fake_api(*, ahead_by=1, cross_pr=None, mirror_pr=None, mirror_sha=None, reject_cross=False, raced_pr=False, raced_mirror=False, conflict=False):
    module = load_script()
    calls = []

    def api(method, path, body=None):
        calls.append((method, path, body))
        if path == f'/repos/{UPSTREAM}/git/ref/heads/main':
            return {'object': {'sha': UPSTREAM_SHA}}
        if path == f'{ROOT}/compare/main...ElainaCore:{UPSTREAM_SHA}?per_page=1':
            return {'ahead_by': ahead_by, 'base_commit': {'sha': BASE_SHA}}
        if path == CROSS_QUERY:
            existing = cross_pr or (raced_pr and any(call[0] == 'POST' for call in calls))
            return [{'number': 42}] if existing else []
        if path == MIRROR_QUERY:
            existing = mirror_pr or (raced_mirror and any(call[2] and call[2]['head'] == MIRROR for call in calls))
            return [{'number': 42}] if existing else []
        if path == f'{ROOT}/git/ref/heads/{MIRROR}':
            return {'object': {'sha': mirror_sha}}
        if method == 'POST' and path == f'{ROOT}/pulls':
            if reject_cross and body['head'] == 'ElainaCore:main':
                raise module.ApiError(method, path, 422, ('head=invalid',))
            if raced_mirror and body['head'] == MIRROR:
                raise module.ApiError(method, path, 422, ('head=already_exists',))
            return {'number': 42}
        if path == f'{ROOT}/pulls/42':
            if mirror_pr or any(call[2] and call[2]['head'] == MIRROR for call in calls):
                return pull(FORK, MIRROR, conflict=conflict)
            return cross_pr or pull(conflict=conflict)
        pytest.fail(f'Unexpected request {method} {path}')

    return module, api, calls


def test_new_upstream_commit_opens_cross_fork_pr():
    module, api, calls = fake_api()
    result = module.propose(api, 'https://github.com/xmxxc/QQBotForge/actions/runs/1')
    assert result == {'pr_number': 42, 'upstream_sha': UPSTREAM_SHA, 'base_sha': BASE_SHA, 'mergeability': 'ready'}
    post = next(body for method, _, body in calls if method == 'POST')
    assert post['head'] == 'ElainaCore:main'
    assert post['head_repo'] == 'ElainaCore/ElainaBot_v2'
    assert post['base'] == 'main'
    assert 'Refs #100' in post['body']
    assert all('/git/refs' not in path for _, path, _ in calls)


def test_no_new_upstream_commit_does_nothing():
    module, api, calls = fake_api(ahead_by=0)
    assert module.propose(api, 'run') == {}
    assert len(calls) == 2
    assert all('/pulls' not in path for _, path, _ in calls)


@pytest.mark.parametrize('existing', ['cross', 'mirror'])
def test_existing_pr_is_reused(existing):
    module, api, calls = fake_api(cross_pr=pull() if existing == 'cross' else None, mirror_pr=existing == 'mirror')
    assert module.propose(api, 'run')['pr_number'] == 42
    assert all(method == 'GET' for method, _, _ in calls)


def test_422_uses_mirror_at_compared_commit():
    module, api, calls = fake_api(mirror_sha=UPSTREAM_SHA, reject_cross=True)
    assert module.propose(api, 'run')['pr_number'] == 42
    posts = [body for method, path, body in calls if method == 'POST' and path == f'{ROOT}/pulls']
    assert [body['head'] for body in posts] == ['ElainaCore:main', MIRROR]
    assert 'head_repo' not in posts[-1]
    assert all('/git/refs' not in path for _, path, _ in calls)


def test_422_reuses_a_pr_created_during_first_post():
    module, api, calls = fake_api(reject_cross=True, raced_pr=True)
    assert module.propose(api, 'run')['pr_number'] == 42
    assert [body['head'] for method, _, body in calls if method == 'POST'] == ['ElainaCore:main']


def test_422_rejects_mirror_at_different_commit():
    module, api, calls = fake_api(mirror_sha='f' * 40, reject_cross=True)
    with pytest.raises(RuntimeError, match='HTTP 422.*SHA 不一致'):
        module.propose(api, 'run')
    assert [body['head'] for method, _, body in calls if method == 'POST'] == ['ElainaCore:main']


def test_existing_pr_at_different_commit_requires_reconciliation():
    module, api, calls = fake_api(cross_pr=pull(head_sha='f' * 40))
    with pytest.raises(RuntimeError, match='PR #42 的 head'):
        module.propose(api, 'run')
    assert all(method == 'GET' for method, _, _ in calls)


def test_conflict_is_reported_with_fixed_base_and_head():
    module, api, _ = fake_api(conflict=True)
    assert module.propose(api, 'run') == {
        'pr_number': 42,
        'upstream_sha': UPSTREAM_SHA,
        'base_sha': BASE_SHA,
        'mergeability': 'conflict',
    }


def test_validation_failure_suggests_a_verified_same_repo_head(monkeypatch, capsys):
    module = load_script()
    monkeypatch.setenv('GITHUB_REPOSITORY', 'xmxxc/QQBotForge')
    monkeypatch.setenv('GITHUB_RUN_ID', '1')
    monkeypatch.setenv('GH_TOKEN', 'synthetic-secret')
    calls = []

    def urlopen(request, **kwargs):
        calls.append(request.full_url)
        if '/ElainaCore/ElainaBot_v2/' in request.full_url:
            assert request.get_header('Authorization') is None
            return io.BytesIO(b'{"object":{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}}')
        if '/compare/' in request.full_url:
            return io.BytesIO(b'{"ahead_by":1,"base_commit":{"sha":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}}')
        if '/git/ref/' in request.full_url:
            raise HTTPError(request.full_url, 404, 'synthetic URL reason', {}, None)
        if request.get_method() == 'GET':
            return io.BytesIO(b'[]')
        body = b'{"message":"synthetic-secret","errors":[{"field":"head","code":"invalid","message":"synthetic-private"}]}'
        raise HTTPError(request.full_url, 422, 'synthetic URL reason', {}, io.BytesIO(body))

    monkeypatch.setattr(module, 'urlopen', urlopen)
    with pytest.raises(SystemExit) as error:
        module.main()

    message = str(error.value)
    assert 'HTTP 422' in message and 'POST' in message
    assert 'head=invalid' in message and 'sync/upstream-' + 'a' * 40 in message
    assert 'synthetic-' not in message + capsys.readouterr().out
    assert any('/git/ref/heads/sync/upstream-' in url for url in calls)



@pytest.mark.parametrize(
    ('responses', 'mergeability', 'reads'),
    [
        ([None, False], 'conflict', 2),
        ([None, True], 'ready', 2),
        ([None, None, None], 'pending', 3),
    ],
)
def test_waits_for_mergeability_with_a_bounded_read_budget(monkeypatch, responses, mergeability, reads):
    module, api, calls = fake_api()
    delays = []
    monkeypatch.setattr(module, 'sleep', delays.append, raising=False)
    mergeable = iter(responses)

    def api_with_pending(method, path, body=None):
        result = api(method, path, body)
        if (method, path) == ('GET', f'{ROOT}/pulls/42'):
            result['mergeable'] = next(mergeable)
        return result

    output = module.propose(api_with_pending, 'run')
    assert output['mergeability'] == mergeability
    assert calls.count(('GET', f'{ROOT}/pulls/42', None)) == reads
    assert len(delays) == reads - 1


def test_mergeability_poll_rejects_changed_head(monkeypatch):
    module, api, calls = fake_api()
    monkeypatch.setattr(module, 'sleep', lambda _: None, raising=False)

    def api_with_moving_head(method, path, body=None):
        result = api(method, path, body)
        if (method, path) == ('GET', f'{ROOT}/pulls/42'):
            if calls.count(('GET', f'{ROOT}/pulls/42', None)) == 1:
                result['mergeable'] = None
            else:
                result['head']['sha'] = 'f' * 40
        return result

    with pytest.raises(RuntimeError, match='PR #42 的 head'):
        module.propose(api_with_moving_head, 'run')


def test_mirror_422_reuses_concurrently_created_pr():
    module, api, calls = fake_api(mirror_sha=UPSTREAM_SHA, reject_cross=True, raced_mirror=True)
    assert module.propose(api, 'run')['pr_number'] == 42
    assert calls[-2:] == [('GET', MIRROR_QUERY, None), ('GET', f'{ROOT}/pulls/42', None)]
    assert [body['head'] for method, _, body in calls if method == 'POST'] == ['ElainaCore:main', MIRROR]



def test_pr_create_403_names_the_required_permission_without_raw_error(monkeypatch):
    module = load_script()
    monkeypatch.setenv('GH_TOKEN', 'synthetic-secret')

    def forbidden(request, **_):
        body = io.BytesIO(b'{"message":"synthetic-private"}')
        raise HTTPError(request.full_url, 403, 'synthetic-reason', {}, body)

    monkeypatch.setattr(module, 'urlopen', forbidden)
    with pytest.raises(module.ApiError) as caught:
        module.github_api('POST', f'{ROOT}/pulls', {'head': 'ElainaCore:main', 'base': 'main'})

    message = str(caught.value)
    assert 'HTTP 403' in message
    assert 'GitHub Actions 创建 PR' in message and 'pull-requests: write' in message
    assert 'synthetic-' not in message
