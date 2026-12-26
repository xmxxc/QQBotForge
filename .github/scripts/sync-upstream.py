"""Propose an upstream PR without write access to repository contents."""

import json
import os
import re
import sys
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

REPOSITORY = 'xmxxc/QQBotForge'
UPSTREAM = 'ElainaCore/ElainaBot_v2'
BASE = 'main'
UPSTREAM_HEAD = 'ElainaCore:main'
PREFIX = f'/repos/{REPOSITORY}'
PULLS = f'{PREFIX}/pulls'
MERGEABILITY_READS = 3
VALIDATION_FIELDS = ('base', 'head', 'head_repo', 'title')
VALIDATION_CODES = ('missing', 'missing_field', 'invalid', 'already_exists', 'unprocessable', 'custom')
VALIDATION_RESOURCES = ('PullRequest', 'Repository', 'Issue')


class ApiError(RuntimeError):
    def __init__(self, method, path, status=None, errors=(), *, rate_limited=False):
        self.status = status
        location = f'{method} {path.split("?", 1)[0]}'
        result = f'HTTP {status}' if status is not None else '请求失败'
        if rate_limited or status == 429:
            category = 'rate-limited'
            hint = '等待 GitHub 限流解除后再运行'
        elif status == 403:
            category = 'forbidden'
            hint = '请检查仓库的 Actions 访问策略及提议 job 权限'
            if method == 'POST' and path == PULLS:
                hint = '请检查仓库是否允许 GitHub Actions 创建 PR，以及提议 job 是否具有 pull-requests: write'
        elif status == 422:
            category = f'validation: {", ".join(errors) or "unknown"}'
            hint = '请核对 PR 来源分支、目标分支及两端差异，或检查是否触发 GitHub 提交频率限制'
        else:
            category, hint = {
                None: ('transport', '请检查连接或响应格式，确认已有 PR 后重试'),
                401: ('authentication', '请检查本次运行的 GitHub Actions 令牌配置'),
                404: ('not-found-or-inaccessible', '请核对仓库、分支或 PR 是否存在且可读'),
            }.get(status, ('unexpected', '请查看 GitHub 服务状态并在重试前确认已有 PR'))
        super().__init__(f'GitHub API {location} → {result}（{category}）。{hint}')


def validation_errors(error):
    try:
        errors = json.loads(error.read(8193)).get('errors', [])
    except (AttributeError, OSError, ValueError):
        return ()
    if not isinstance(errors, list):
        return ()
    details = []
    for item in errors[:5]:
        if not isinstance(item, dict) or item.get('code') not in VALIDATION_CODES:
            continue
        field, resource, code = item.get('field'), item.get('resource'), item['code']
        if field in VALIDATION_FIELDS:
            details.append(f'{field}={code}')
        elif resource in VALIDATION_RESOURCES:
            details.append(f'{resource}={code}')
    return tuple(details)


def github_api(method, path, body=None):
    request = Request(
        'https://api.github.com' + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={'Accept': 'application/vnd.github+json', 'Content-Type': 'application/json'},
        method=method,
    )
    if path.startswith(PREFIX + '/'):
        request.add_unredirected_header('Authorization', 'Bearer ' + os.environ['GH_TOKEN'])
    try:
        with urlopen(request, timeout=30) as response:
            return json.load(response)
    except HTTPError as error:
        headers = error.headers or {}
        rate_limited = error.code == 403 and ('Retry-After' in headers or headers.get('X-RateLimit-Remaining') == '0')
        with error:
            errors = validation_errors(error) if error.code == 422 else ()
        raise ApiError(method, path, error.code, errors, rate_limited=rate_limited) from None
    except (URLError, OSError, ValueError):
        raise ApiError(method, path) from None


def sha(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{40}', value):
        raise RuntimeError('GitHub 未返回有效的 Git 提交 SHA，请重试')
    return value


def find_pr(api, head):
    query = urlencode({'state': 'open', 'base': BASE, 'head': head})
    prs = api('GET', f'{PULLS}?{query}')
    if not isinstance(prs, list) or (prs and not isinstance(prs[0], dict)):
        raise RuntimeError('GitHub 未返回有效的打开 PR 列表，请重试')
    return prs[0] if prs else None


def create_pr(api, run_url, head):
    body = {
        'title': '同步 ElainaCore/ElainaBot_v2 main',
        'head': head,
        'base': BASE,
        'body': '每周上游同步候选，由主人审查并决定是否合并。\n\n'
        '上游分支：ElainaCore/ElainaBot_v2 main；精确 SHA 由 PR head 与验证 job 记录。\n\n'
        f'合并树 CI 将在[本次工作流]({run_url})的独立只读 job 运行并回写结果。'
        '如普通 PR 检查等待运行批准，请由主人批准后核对必需检查。\n\n'
        'Refs #100\nRefs #59\n\n🤖 Generated with [Codex](https://openai.com/codex/)\n',
    }
    return api('POST', PULLS, body)


def reuse_pr(api, mirror_ref, base_sha, upstream_sha):
    for route, head, repository, ref in (
        ('跨仓只读复用', UPSTREAM_HEAD, UPSTREAM, BASE),
        ('同仓复用', f'xmxxc:{mirror_ref}', REPOSITORY, mirror_ref),
    ):
        try:
            pr = find_pr(api, head)
            if pr is not None:
                return describe_pr(api, pr, repository, ref, base_sha, upstream_sha)
        except RuntimeError as error:
            raise RuntimeError(f'{route}（{head}）核对失败。{error}') from None
    return None


def read_pr(api, number, head_repo, head_ref, base_sha, upstream_sha):
    if type(number) is not int or number < 1:
        raise RuntimeError('GitHub 未返回有效的 PR 编号，请重试')
    pr = api('GET', f'{PULLS}/{number}')
    if not isinstance(pr, dict):
        raise RuntimeError(f'GitHub 未返回 PR #{number} 的有效详情，请重试')
    for side, repository, ref, commit in (
        ('base', REPOSITORY, BASE, base_sha),
        ('head', head_repo, head_ref, upstream_sha),
    ):
        endpoint = pr.get(side)
        repo = endpoint.get('repo') if isinstance(endpoint, dict) else None
        if not isinstance(repo, dict) or (repo.get('full_name'), endpoint.get('ref'), endpoint.get('sha')) != (repository, ref, commit):
            raise RuntimeError(f'PR #{number} 的 {side} 与已验证仓库、分支或提交不一致，请核对现有 PR 后重试')
    if pr.get('state') != 'open':
        raise RuntimeError(f'PR #{number} 已离开打开状态，请重试')
    return pr


def describe_pr(api, pr, head_repo, head_ref, base_sha, upstream_sha):
    number = pr.get('number')
    mergeability = 'pending'
    for attempt in range(MERGEABILITY_READS):
        if attempt:
            sleep(2)
        pr = read_pr(api, number, head_repo, head_ref, base_sha, upstream_sha)
        mergeable = pr.get('mergeable')
        if isinstance(mergeable, bool):
            mergeability = 'ready' if mergeable else 'conflict'
            break
    return {
        'pr_number': number,
        'upstream_sha': upstream_sha,
        'base_sha': base_sha,
        'mergeability': mergeability,
    }


def report_concurrent_pr(api, created_number, mirror_ref, base_sha, upstream_sha):
    pr_url = f'https://github.com/{REPOSITORY}/pull/'
    try:
        cross_pr = find_pr(api, UPSTREAM_HEAD)
        if cross_pr is None:
            return
        cross_number = cross_pr.get('number')
        read_pr(api, cross_number, UPSTREAM, BASE, base_sha, upstream_sha)
    except RuntimeError as error:
        print(f'{pr_url}{created_number} 创建后并存核对未完成。{error}。请维护者核对两条来源分支的打开 PR。', file=sys.stderr)
        return
    print(
        f'发现并存的打开 PR。{pr_url}{created_number}（{REPOSITORY}:{mirror_ref}）和 '
        f'{pr_url}{cross_number}（{UPSTREAM}:{BASE}）均以 {REPOSITORY}:{BASE} 为目标，'
        f'base {base_sha}，head {upstream_sha}。请维护者协调保留哪张 PR，并处理另一张。',
        file=sys.stderr,
    )


def propose(api, run_url):
    upstream_sha = sha(api('GET', f'/repos/{UPSTREAM}/git/ref/heads/main')['object']['sha'])
    comparison = api('GET', f'{PREFIX}/compare/{BASE}...ElainaCore:{upstream_sha}?per_page=1')
    if comparison['ahead_by'] == 0:
        return {}
    base_sha = sha(comparison['base_commit']['sha'])
    mirror_ref = f'sync/upstream-{upstream_sha}'
    existing = reuse_pr(api, mirror_ref, base_sha, upstream_sha)
    if existing is not None:
        return existing
    prepare_hint = f'请核对仓库 {REPOSITORY} 的分支 {mirror_ref} 和上游提交 {upstream_sha}'
    try:
        mirror = api('GET', f'{PREFIX}/git/ref/heads/{mirror_ref}')
    except ApiError as error:
        if error.status != 404:
            raise RuntimeError(f'同仓预备分支读取失败。{error}') from None
        # Distinguish an absent mirror from missing repository access or a stale base.
        base = api('GET', f'{PREFIX}/git/ref/heads/{BASE}')
        if base.get('object', {}).get('sha') != base_sha:
            raise RuntimeError('main 已变化或无法核对，请重新运行同步检查') from None
        return {'upstream_sha': upstream_sha, 'base_sha': base_sha, 'mergeability': 'preview'}
    commit = mirror.get('object') if isinstance(mirror, dict) else None
    if (
        not isinstance(commit, dict)
        or mirror.get('ref') != f'refs/heads/{mirror_ref}'
        or commit.get('type') != 'commit'
        or commit.get('sha') != upstream_sha
    ):
        raise RuntimeError(f'同仓预备分支的引用或 SHA 不一致。{prepare_hint}')

    existing = reuse_pr(api, mirror_ref, base_sha, upstream_sha)
    if existing is not None:
        return existing
    try:
        pr = create_pr(api, run_url, mirror_ref)
    except ApiError as error:
        if error.status != 422:
            raise RuntimeError(f'同仓创建（{mirror_ref}）失败。{error}。创建后未重查 PR') from None
        try:
            existing = reuse_pr(api, mirror_ref, base_sha, upstream_sha)
        except RuntimeError as lookup_error:
            raise RuntimeError(f'同仓创建（{mirror_ref}）失败。{error}。重查失败。{lookup_error}') from None
        if existing is None:
            raise RuntimeError(f'同仓创建（{mirror_ref}）失败。{error}。重查跨仓和同仓均未找到可复用的打开 PR') from None
        return existing
    try:
        created = describe_pr(api, pr, REPOSITORY, mirror_ref, base_sha, upstream_sha)
    except RuntimeError as error:
        raise RuntimeError(f'同仓创建（{mirror_ref}）后核对 PR 失败。{error}') from None
    report_concurrent_pr(api, created['pr_number'], mirror_ref, base_sha, upstream_sha)
    return created


def main():
    if os.environ['GITHUB_REPOSITORY'] != REPOSITORY:
        raise SystemExit('只允许在 xmxxc/QQBotForge 运行上游同步')
    try:
        outputs = propose(github_api, f'https://github.com/{REPOSITORY}/actions/runs/{os.environ["GITHUB_RUN_ID"]}')
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
        for name, value in outputs.items():
            output.write(f'{name}={value}\n')


if __name__ == '__main__':
    main()
