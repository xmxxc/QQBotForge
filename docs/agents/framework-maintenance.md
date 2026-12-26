# QQBotForge 的维护范围

继续用一个仓库。上游负责通用功能，`main` 同步上游并保留 QQBotForge 需要的通用能力，`personal` 放自用业务和部署。新增业务优先写在插件或模块里。日常发布仍从 `personal` 出整套可运行版本。

## 为什么现在还要保留框架

以 ElainaBot_v2 的 `7dd5b9c` 为基准，合并前 QQBotForge 的 `6f3338f` 缺少上游 53 个提交，模拟合并涉及 34 个冲突文件。合并后框架与上游在 `core/` 仍有 30 个文件不同。仅复制插件会丢掉以下行为。

| 行为 | 需要框架配合的原因 | 回归入口 |
| --- | --- | --- |
| 口令和引用脱敏 | 在普通日志、插件分发和连接拥堵时的临时存储之前识别敏感消息 | `tests/test_issue216_sensitive_messages.py` |
| 群状态与授权 | 接收事件时登记先后顺序，断线和重载后重新确认群状态，发出账号信息前复核权限 | `tests/bot_modules/test_group_state_wiring.py`、`tests/bot_modules/test_ninja3_menus_send_gate.py` |
| 手动更新与失败回滚 | 需要旧进程让出运行权，新进程通过连接检查，再确认更新 | `tests/test_updater_transactions.py`、`tests/test_supervision.py` |

## 改动放哪里

- `main` 维护事件、存储、模块接口和更新流程。跟随上游整体更新 `web/dist`。连接状态脚本和更新页分别放在 `web/connection-status.js`、`web/forge/`。同步后用真实浏览器验证两处入口，避免上游导出名变化导致页面打不开。
- `personal` 维护 `plugins/ninja3`、`plugins/account_sharing`、群状态、授权、主人菜单、自助问答及部署文件。框架缺少可复用接口时，先在 `main` 单独实现接口，再合入 `personal`。
- `ci-assets` 放共享测试。改动这里的用例时，先发布测试提交，再在两个工作流中固定同一个完整 SHA。源分支和测试分支按 CI 的脚本叠加，避免同一路径出现两份不同内容。

本次同步后，`personal` 与同步后的框架在 `core/` 和 `web/` 只有五个文件不同。优先收敛两类差异。

1. `core/message/sensitive.py` 在插件停用时也要保护“同步口令”。将来可以把规则移到进程启动时必定加载的配置，迁移前先验证缺少配置、插件停用和重载时仍然脱敏。
2. `core/services/supervision.py` 及 `web/api.py`、`web/tools/_bot/restart.py`、`web/tools/_updater/supervisor.py` 处理受管进程的停止、重启和回滚。等通用生命周期接口能覆盖这些操作，再把部署逻辑移出框架。

## 下次同步

先按[上游同步说明](../framework-updates.md#上游同步)核对固定提交和冲突。合并到框架候选分支后，先验证框架，再将它合入自用候选分支。以下命令中的变量分别指向选定的上游、框架候选和自用候选提交。

```sh
git rev-list --count "$FRAMEWORK..$UPSTREAM"
git diff --exit-code "$UPSTREAM" "$FRAMEWORK" -- web/dist
git diff --name-status "$FRAMEWORK" "$PERSONAL" -- core web
```

第一项应为 0，第二项应无差异。第三项用于逐项复查自用版新增的框架改动。两条分支分别按 CI 运行 Ruff、Mypy 和 pytest。浏览器用例需要 Playwright 和 Chromium，更新页与连接状态测试支持用 `PANEL_CHROME` 指定可执行文件。

拆仓前先用干净的上游版本安装业务扩展，验证上述三类行为和升级回滚。能独立安装、验证与发布的插件可以先拆出。任何仍需改动框架才能保证安全的功能继续随整套版本交付。
