# QQBotForge 的维护范围

继续用一个仓库。上游负责通用功能，`main` 同步上游并保留 QQBotForge 需要的通用能力，`personal` 放自用业务和部署。新增业务优先写在插件或模块里。日常发布仍从 `personal` 出整套可运行版本。

## 为什么现在还要保留框架

以 ElainaBot_v2 的 `7dd5b9c` 为基准，合并前 QQBotForge 的 `6f3338f` 缺少上游 53 个提交，模拟合并涉及 34 个冲突文件。框架仍保留事件处理、恢复和更新方面的差异。仅复制插件会丢掉以下行为。

| 行为 | 需要框架配合的原因 | 回归入口 |
| --- | --- | --- |
| 口令和引用脱敏 | 在普通日志、插件分发和连接拥堵时的临时存储之前识别敏感消息 | `tests/test_issue216_sensitive_messages.py` |
| 群状态与授权 | 接收事件时登记先后顺序，断线和重载后重新确认群状态，发出账号信息前复核权限 | `tests/bot_modules/test_group_state_wiring.py`、`tests/bot_modules/test_ninja3_menus_send_gate.py` |
| 手动更新与失败回滚 | 需要旧进程让出运行权，新进程通过连接检查，再确认更新 | `tests/test_updater_transactions.py`、`tests/test_supervision.py` |

## 改动放哪里

- `main` 维护事件、存储、模块接口和更新流程。跟随上游整体更新 `web/dist`。连接状态脚本和更新页分别放在 `web/connection-status.js`、`web/forge/`。同步后用真实浏览器验证两处入口，避免上游导出名变化导致页面打不开。
- `personal` 维护 `plugins/ninja3`、`plugins/account_sharing`、群状态、授权、主人菜单、自助问答及部署文件。框架缺少可复用接口时，先在 `main` 单独实现接口，再合入 `personal`。
- `ci-assets` 放共享测试。改动这里的用例时，先发布测试提交，再在两个工作流中固定同一个完整 SHA。源分支和测试分支按 CI 的脚本叠加，避免同一路径出现两份不同内容。

## 分支边界

自用版和它合入的框架版本共用同一份 `core/`、`web/`、启动脚本、运维文件、示例配置、系统插件和内置模块。进程守护默认关闭，两版均可通过 `supervision.enabled` 启用。自用版在依赖清单末尾补充业务依赖，额外忽略运行数据目录。

- 根目录的 `personal.toml` 只随自用版发布。里面是同步命令的前缀和更新后的群状态提示，不存实际密码。即使插件暂时停用，框架仍按已有敏感输入流程处理。忍3的交互和口令更新逻辑由插件负责。
- 框架版跟随 `main`，自用版跟随 `personal`。无需修改本机配置。发布自用版时请保留 `personal.toml`，不要把它复制到框架版。
- CI 对照最近一次合入的框架提交检查共享目录。框架有后续更新时，自用版可以按计划再同步。合并框架时保留 Git 合并关系，避免把框架提交压成一个新的业务提交。

## 下次同步

先按[上游同步说明](../framework-updates.md#上游同步)核对固定提交和冲突。合并到框架候选分支后，先验证框架，再将它合入自用候选分支。以下命令中的变量分别指向选定的上游、框架候选和自用候选提交。

```sh
git rev-list --count "$FRAMEWORK..$UPSTREAM"
git diff --exit-code "$UPSTREAM" "$FRAMEWORK" -- web/dist
git diff --exit-code "$FRAMEWORK" "$PERSONAL" -- core web
```

第一项应为 0，第二项应无差异。第三项也应无差异。在自用候选分支执行 `python .github/scripts/check-branches.py personal "$FRAMEWORK"` 可复查完整范围。两条分支分别按 CI 运行 Ruff、Mypy 和 pytest。浏览器用例需要 Playwright 和 Chromium，更新页与连接状态测试支持用 `PANEL_CHROME` 指定可执行文件。

拆仓前先用干净的上游版本安装业务扩展，验证上述三类行为和升级回滚。能独立安装、验证与发布的插件可以先拆出。任何仍需改动框架才能保证安全的功能继续随整套版本交付。
