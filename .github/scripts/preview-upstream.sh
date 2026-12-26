#!/usr/bin/env bash
set -euo pipefail
[[ "$BASE" =~ ^[0-9a-f]{40}$ && "$UPSTREAM" =~ ^[0-9a-f]{40}$ ]]
git fetch --no-tags https://github.com/ElainaCore/ElainaBot_v2.git "$UPSTREAM"
test "$(git rev-parse FETCH_HEAD)" = "$UPSTREAM"
result=0
git merge-tree --write-tree --name-only --no-messages "$BASE" "$UPSTREAM" > "$RUNNER_TEMP/preview" || result=$?
if [ "$result" -gt 1 ]; then exit "$result"; fi
count=$(git rev-list --count "$BASE..$UPSTREAM")
conflicts=$(tail -n +2 "$RUNNER_TEMP/preview" | grep -c . || true)
echo "::notice::上游新增 $count 个提交，模拟合并有 $conflicts 个冲突文件。请查看运行摘要。"
{
  printf '### 上游新增 %s 个提交，模拟合并有 %s 个冲突文件\n\n' "$count" "$conflicts"
  printf '当前 main 为 %s，上游为 %s。尚未建分支、创建 PR 或运行合并测试。\n\n' "$BASE" "$UPSTREAM"
  printf '[查看差异](https://github.com/xmxxc/QQBotForge/compare/%s...ElainaCore:%s)\n\n' "$BASE" "$UPSTREAM"
  tail -n +2 "$RUNNER_TEMP/preview" | sed 's/^/    /'
  printf '\n如需发起同步，请在本地执行下列命令并重新运行本工作流。\n\n'
  printf '    git fetch --no-tags https://github.com/ElainaCore/ElainaBot_v2.git %s\n' "$UPSTREAM"
  printf '    git push --force-with-lease=refs/heads/sync/upstream-%s: https://github.com/xmxxc/QQBotForge.git %s:refs/heads/sync/upstream-%s\n' "$UPSTREAM" "$UPSTREAM" "$UPSTREAM"
} >> "$GITHUB_STEP_SUMMARY"
