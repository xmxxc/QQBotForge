"""Scheduled sync proposals use only GitHub's PR API, without pushing branches."""

import importlib.util
import io
import json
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


def fake_api(*, ahead_by=1, cross_pr=None, mirror_pr=False, race=None, conflict=False):
    module = load_script()
    calls = []

    def api(method, path, body=None):
        calls.append((method, path, body))
        if path == f'/repos/{UPSTREAM}/git/ref/heads/main':
            return {'object': {'sha': UPSTREAM_SHA}}
        if path == f'{ROOT}/compare/main...ElainaCore:{UPSTREAM_SHA}?per_page=1':
            return {'ahead_by': ahead_by, 'base_commit': {'sha': BASE_SHA}}
        if path == CROSS_QUERY:
            existing = cross_pr or (race == 'cross' and any(call[0] == 'POST' for call in calls))
            return [{'number': 42}] if existing else []
        if path == MIRROR_QUERY:
            existing = mirror_pr or (race == 'mirror' and any(call[0] == 'POST' for call in calls))
            return [{'number': 42}] if existing else []
        if path == f'{ROOT}/git/ref/heads/{MIRROR}':
            return {'ref': f'refs/heads/{MIRROR}', 'object': {'type': 'commit', 'sha': UPSTREAM_SHA}}
        if method == 'POST' and path == f'{ROOT}/pulls':
            assert body['head'] == MIRROR
            if race:
                raise module.ApiError(method, path, 422, ('head=already_exists',))
            return {'number': 42}
        if path == f'{ROOT}/pulls/42':
            if cross_pr or race == 'cross':
                return cross_pr or pull(conflict=conflict)
            return pull(FORK, MIRROR, conflict=conflict)
        pytest.fail(f'Unexpected request {method} {path}')

    return module, api, calls


def test_new_upstream_commit_opens_pr_from_prepared_branch():
    module, api, calls = fake_api()
    result = module.propose(api, 'https://github.com/xmxxc/QQBotForge/actions/runs/1')
    assert result == {'pr_number': 42, 'upstream_sha': UPSTREAM_SHA, 'base_sha': BASE_SHA, 'mergeability': 'ready'}
    post = next(body for method, _, body in calls if method == 'POST')
    assert post['head'] == MIRROR
    assert 'head_repo' not in post
    assert post['base'] == 'main'
    assert 'Refs #100' in post['body']
    assert [(method, path) for method, path, _ in calls if method != 'GET'] == [('POST', f'{ROOT}/pulls')]


def test_no_new_upstream_commit_does_nothing():
    module, api, calls = fake_api(ahead_by=0)
    assert module.propose(api, 'run') == {}
    assert len(calls) == 2
    assert all('/pulls' not in path for _, path, _ in calls)


@pytest.mark.parametrize('existing', ['cross', 'mirror', 'both'])
def test_existing_pr_is_reused(existing):
    module, api, calls = fake_api(
        cross_pr=pull() if existing in ('cross', 'both') else None,
        mirror_pr=existing in ('mirror', 'both'),
    )
    assert module.propose(api, 'run')['pr_number'] == 42
    assert all(method == 'GET' for method, _, _ in calls)
    assert any(path == MIRROR_QUERY for _, path, _ in calls) == (existing == 'mirror')


def test_prepared_branch_works_when_cross_fork_creation_would_be_forbidden():
    module, api, calls = fake_api()

    def same_repo_only(method, path, body=None):
        if method == 'POST' and body['head'] == 'ElainaCore:main':
            raise module.ApiError(method, path, 403)
        return api(method, path, body)

    assert module.propose(same_repo_only, 'run')['pr_number'] == 42
    posts = [body for method, _, body in calls if method == 'POST']
    assert [body['head'] for body in posts] == [MIRROR]
    assert 'head_repo' not in posts[0]


@pytest.mark.parametrize('route', ['cross', 'mirror'])
def test_reuses_pr_opened_while_reading_prepared_branch(route):
    module, api, calls = fake_api()
    opened = False
    query = CROSS_QUERY if route == 'cross' else MIRROR_QUERY
    candidate = pull() if route == 'cross' else pull(FORK, MIRROR)

    def external_proposal(method, path, body=None):
        nonlocal opened
        if (method, path) == ('GET', query) and opened:
            return [{'number': 43}]
        if (method, path) == ('GET', f'{ROOT}/pulls/43'):
            return {**candidate, 'number': 43}
        if path == f'{ROOT}/git/ref/heads/{MIRROR}':
            opened = True
        return api(method, path, body)

    assert module.propose(external_proposal, 'run')['pr_number'] == 43
    assert all(method == 'GET' for method, _, _ in calls)


@pytest.mark.parametrize('case', ['matching', 'moved', 'malformed'])
def test_successful_create_checks_for_a_concurrent_cross_repo_pr(capsys, case):
    module, api, calls = fake_api()
    opened = False

    def external_proposal(method, path, body=None):
        nonlocal opened
        if method == 'POST':
            # Another actor opens a different head after both preflight lists. Both creates succeed.
            opened = True
        if (method, path) == ('GET', CROSS_QUERY) and opened:
            if case == 'malformed':
                return ['synthetic-private']
            return [{'number': 43}]
        if (method, path) == ('GET', f'{ROOT}/pulls/43'):
            head_sha = 'f' * 40 if case == 'moved' else UPSTREAM_SHA
            return {**pull(head_sha=head_sha), 'number': 43, 'html_url': 'https://example.invalid/synthetic-private'}
        return api(method, path, body)

    result = module.propose(external_proposal, 'run')
    assert result == {'pr_number': 42, 'upstream_sha': UPSTREAM_SHA, 'base_sha': BASE_SHA, 'mergeability': 'ready'}
    assert [(method, path) for method, path, _ in calls if method != 'GET'] == [('POST', f'{ROOT}/pulls')]
    captured = capsys.readouterr()
    assert not captured.out
    assert 'synthetic-private' not in captured.err
    if case == 'matching':
        assert '发现并存' in captured.err
        assert f'https://github.com/{FORK}/pull/42（{FORK}:{MIRROR}）' in captured.err
        assert f'https://github.com/{FORK}/pull/43（{UPSTREAM}:main）' in captured.err
        assert f'{FORK}:main' in captured.err
        assert f'base {BASE_SHA}' in captured.err and f'head {UPSTREAM_SHA}' in captured.err
        assert '请维护者协调' in captured.err
    else:
        assert '并存核对未完成' in captured.err
        assert '发现并存' not in captured.err


@pytest.mark.parametrize('race', ['cross', 'mirror'])
def test_422_reuses_a_concurrently_created_pr(race):
    module, api, calls = fake_api(race=race)
    assert module.propose(api, 'run')['pr_number'] == 42
    post_index = next(index for index, (method, _, _) in enumerate(calls) if method == 'POST')
    queries = [('GET', CROSS_QUERY, None), ('GET', MIRROR_QUERY, None)]
    assert calls[post_index - 2 : post_index] == queries
    assert calls[post_index + 1 : -1] == (queries if race == 'mirror' else queries[:1])
    assert calls[-1] == ('GET', f'{ROOT}/pulls/42', None)
    assert [body['head'] for method, _, body in calls if method == 'POST'] == [MIRROR]


@pytest.mark.parametrize('bad_field', ['ref', 'sha'])
def test_rejects_prepared_branch_at_wrong_ref_or_commit(bad_field):
    module, api, calls = fake_api()

    def wrong_ref(method, path, body=None):
        result = api(method, path, body)
        if path == f'{ROOT}/git/ref/heads/{MIRROR}':
            if bad_field == 'ref':
                result['ref'] = 'refs/heads/another-branch'
            else:
                result['object']['sha'] = 'f' * 40
        return result

    with pytest.raises(RuntimeError, match=f'引用或 SHA 不一致.*{FORK}.*{MIRROR}'):
        module.propose(wrong_ref, 'run')
    assert all(method == 'GET' for method, _, _ in calls)


def test_existing_pr_at_different_commit_requires_reconciliation():
    module, api, calls = fake_api(cross_pr=pull(head_sha='f' * 40))
    with pytest.raises(RuntimeError, match='PR #42 的 head'):
        module.propose(api, 'run')
    assert all(method == 'GET' for method, _, _ in calls)


def test_created_pr_must_still_match_the_prepared_head():
    module, api, calls = fake_api()

    def changed_head(method, path, body=None):
        result = api(method, path, body)
        if path == f'{ROOT}/pulls/42':
            result['head']['sha'] = 'f' * 40
        return result

    with pytest.raises(RuntimeError, match='同仓创建.*后核对 PR 失败.*PR #42 的 head'):
        module.propose(changed_head, 'run')
    assert [body['head'] for method, _, body in calls if method == 'POST'] == [MIRROR]


def test_conflict_is_reported_with_fixed_base_and_head():
    module, api, _ = fake_api(conflict=True)
    assert module.propose(api, 'run') == {
        'pr_number': 42,
        'upstream_sha': UPSTREAM_SHA,
        'base_sha': BASE_SHA,
        'mergeability': 'conflict',
    }


def test_missing_branch_runs_read_only_preview(monkeypatch, capsys, tmp_path):
    module = load_script()
    monkeypatch.setenv('GITHUB_REPOSITORY', 'xmxxc/QQBotForge')
    monkeypatch.setenv('GITHUB_RUN_ID', '1')
    monkeypatch.setenv('GH_TOKEN', 'synthetic-secret')
    calls = []

    def urlopen(request, **kwargs):
        calls.append(request.full_url)
        assert request.get_method() == 'GET'
        if '/ElainaCore/ElainaBot_v2/' in request.full_url:
            assert request.get_header('Authorization') is None
            return io.BytesIO(b'{"object":{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}}')
        if '/compare/' in request.full_url:
            return io.BytesIO(b'{"ahead_by":1,"base_commit":{"sha":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}}')
        if request.full_url.endswith('/git/ref/heads/main'):
            return io.BytesIO(json.dumps({'object': {'sha': BASE_SHA}}).encode())
        if '/git/ref/' in request.full_url:
            raise HTTPError(request.full_url, 404, 'synthetic URL reason', {}, None)
        return io.BytesIO(b'[]')

    monkeypatch.setattr(module, 'urlopen', urlopen)
    output = tmp_path / 'outputs'
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    module.main()
    assert dict(line.split('=', 1) for line in output.read_text().splitlines()) == {
        'mergeability': 'preview', 'base_sha': BASE_SHA, 'upstream_sha': UPSTREAM_SHA,
    }
    assert 'synthetic-' not in capsys.readouterr().out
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


@pytest.mark.parametrize(
    ('status', 'headers', 'details', 'category', 'action'),
    [
        (403, {}, b'[]', 'forbidden', 'GitHub Actions 创建 PR'),
        (403, {'X-RateLimit-Remaining': '0'}, b'[]', 'rate-limited', '等待 GitHub 限流解除'),
        (429, {'Retry-After': '60'}, b'[]', 'rate-limited', '等待 GitHub 限流解除'),
        (422, {}, b'[{"field":"head","code":"invalid","message":"synthetic-private"}]', 'validation: head=invalid', '核对 PR 来源分支'),
        (422, {}, b'[{"resource":"PullRequest","code":"custom","message":"synthetic-private"}]', 'validation: PullRequest=custom', '核对 PR 来源分支'),
        (422, {}, b'[{"resource":"synthetic-private","field":"synthetic-private","code":"unexpected"}]', 'validation: unknown', '核对 PR 来源分支'),
    ],
)
def test_creation_failure_reports_route_cause_recheck_and_action(monkeypatch, status, headers, details, category, action):
    module, api, calls = fake_api()
    monkeypatch.setenv('GH_TOKEN', 'synthetic-secret')

    def rejected(request, **_):
        body = io.BytesIO(b'{"message":"synthetic-private","errors":' + details + b'}')
        raise HTTPError(request.full_url, status, 'synthetic-reason', headers, body)

    def reject_post(method, path, body=None):
        if method == 'POST':
            calls.append((method, path, body))
            return module.github_api(method, path, body)
        return api(method, path, body)

    monkeypatch.setattr(module, 'urlopen', rejected)
    with pytest.raises(RuntimeError) as caught:
        module.propose(reject_post, 'run')

    message = str(caught.value)
    assert f'同仓创建（{MIRROR}）失败' in message and f'HTTP {status}（{category}）' in message
    assert action in message
    assert 'synthetic-' not in message
    assert [body['head'] for method, _, body in calls if method == 'POST'] == [MIRROR]
    if status == 422:
        assert '重查跨仓和同仓均未找到可复用的打开 PR' in message
        assert calls[-2:] == [('GET', CROSS_QUERY, None), ('GET', MIRROR_QUERY, None)]
    else:
        assert '创建后未重查 PR' in message
        assert calls[-1][:2] == ('POST', f'{ROOT}/pulls')


def test_failed_recheck_preserves_both_errors_and_stops():
    module, api, calls = fake_api()

    def no_access_during_recheck(method, path, body=None):
        if method == 'POST':
            calls.append((method, path, body))
            raise module.ApiError(method, path, 422, ('PullRequest=custom',))
        if path == CROSS_QUERY and any(method == 'POST' for method, _, _ in calls):
            calls.append((method, path, body))
            raise module.ApiError(method, path, 403)
        return api(method, path, body)

    with pytest.raises(RuntimeError, match='同仓创建.*HTTP 422.*重查失败.*跨仓只读复用.*HTTP 403') as caught:
        module.propose(no_access_during_recheck, 'run')
    assert 'state=open' not in str(caught.value)
    assert [body['head'] for method, _, body in calls if method == 'POST'] == [MIRROR]
