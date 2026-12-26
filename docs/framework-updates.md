# 手动更新 QQBotForge

框架版跟随 `main`，自用版跟随 `personal`。自用版随代码提供仓库根目录的 `personal.toml`，其中保存自用命令前缀和重启提醒。框架版无需该文件。更新时会同时核对当前提交、远端分支顶端和用户选定的目标提交，避免本地临时文件、分支改名或分离 HEAD 导致跨版更新。

旧版更新器曾固定跟随 `personal`。只用框架的旧部署第一次请通过 Git 部署已合入本次修复的 `main`，再使用后台更新。既有自用部署可在 `personal` 发布并通过 CI 后按原流程更新，无需手改配置。

后台「检查更新」「更新到最新」与主人菜单共用 `web.tools._updater.handlers.get_updater()` 返回的 `FrameworkUpdater`；未挂载 Web 面板时传入部署目录 `get_updater(base_dir)` 即可创建同一实例。框架没有定时检查或自动更新任务，旧配置 `auto_update.enabled: true` 也不会启动更新。

## 更新契约

- `await updater.check_for_updates()` 返回 `source`、`environment`、`current_version`、`latest_version`、`gap`、`relation`、`ci_status`、`can_update` 和更新日志。检查失败返回 `error`、`can_update: false`。
- `await updater.update_to_latest()` 或 `await updater.update_to_version(full_sha)` 返回 `success`、`message`，成功时带 `backup_path`、`target_version`、`restart_required` 和 `recovery_reminder`。更新会停止当前应用并自动重启；调用方应在结果中展示对应发行版的恢复提醒。此接口供 #144 主人菜单调用，菜单自身负责主人授权与交互。
- HTTP 保留原有 `/api/update/version`、`check`、`changelog`、`start`、`progress`、`environment` 路径及认证。`POST /start` 接收 JSON 对象，可选 `version`；重复请求在已有任务时返回 409。旧 `force`、`skip_backup`、`auto_restart` 参数不能绕过安全检查、备份或重启。插件市场使用的 `/api/update/mirrors`、`/api/update/mirror`、`/api/update/test-mirrors`（SSE 测速）保持原有语义，只读写市场镜像设置。
- `get_progress()` 与 `get_version_info()['last_update']` 可查询重启后的最终结果和备份路径。进行中的状态为 `switching`、`awaiting_restart`、`awaiting_ws`、`rolling_back`（另记 `phase`、原/目标 SHA 与监护器标识）；终态为 `confirmed`、`rolled_back`、`failed` 或 `rollback_failed`。

## 事务与拒绝条件

更新只获取 `https://github.com/xmxxc/QQBotForge.git` 的对应发行分支。获取不在部署仓库里进行：每次新建临时 bare 仓库，清空全部 `GIT_*` 与 `HTTP(S)_PROXY`/`ALL_PROXY`/`NO_PROXY` 环境变量，设置 `GIT_CONFIG_NOSYSTEM=1`、`GIT_CONFIG_GLOBAL=/dev/null` 和临时 `HOME`，用显式完整 URL 和 refspec fetch，不带凭据助手、额外请求头或代理，禁止重定向。临时仓库只通过 `objects/info/alternates` 复用部署仓库已有对象，以减少下载；随后 `git bundle create` 新对象，在部署仓库 `git bundle unbundle` 导入（只解包，不经过 remote 或传输配置），并核对导入后的提交 tree 与获取结果一致。因此部署仓库的 remote、`url.*.insteadOf`、include/includeIf、代理、`http.extraHeader`、credential 设置都不参与获取。GitHub API 只直连 `api.github.com/repos/xmxxc/QQBotForge`，不读取访问令牌；CI 通过后还会取 GitHub 上该提交的 tree，必须与本地导入的目标 tree 一致。

顺序为（取得部署锁并接管遗留事务）→ 隔离 fetch → 严格后续关系和发行分支归属校验 → CI 与 GitHub tree 校验 → 冲突检查 → SQLite 在线备份 → 暂停插件监视 → `checkout --no-overwrite-ignore --detach`（关闭 hook 与 fsmonitor）→ 核对工作区 → 启动独立监护器（继承部署锁）并确认其就绪 → 停止旧应用 → 监护器启动目标版本。

从备份完成到旧应用退出，更新器独占应用的重启决定权。后台、聊天和定时普通重启在此期间会被拒绝。SIGTERM 或 SIGINT 会取消旧应用的普通重启，即使应用事件循环还在清理。旧应用确认交接前收到停止信号时，更新器取消交接并恢复原提交。确认交接后，监护器仍按原协议在旧应用退出后启动候选版本。启用服务级自动恢复前，服务管理器与监护器需要共享能跨进程退出保留的停机决定，并在启动候选和回滚进程前核对该决定。

CI 必须是目标 SHA 自己在对应发行分支上由 push 触发的 `.github/workflows/ci.yml`，最新 run 成功且该 run 的 GitHub Actions `check` 完成并成功。缺失、进行中、失败、API 不可用或响应无效一律拒绝。无 Git、不是项目 Git 根目录、同提交、倒退、分叉、目标不属于当前发行分支、本地冲突、无法备份、应用未运行、监护器未就绪及并发更新也会拒绝。

保留不冲突的暂存、未暂存、未跟踪和忽略文件。路径有交集时保守拒绝，不执行 reset、clean、stash 或强制覆盖；即使未预检出的冲突也由 Git checkout 拒绝。部署仓库中的所有 Git 命令都带 `-c core.hooksPath=<空目录> -c core.fsmonitor=false`，不会执行 post-checkout、reference-transaction 等 hook 或 fsmonitor；checkout 后核对 HEAD 等于目标，且除切换前已有的主人本地改动外，已跟踪文件与目标 tree 无差异，否则回到原提交并拒绝。非 Git、上传部署及缺失框架文件的启动脚本不再下载 ZIP 补全，请重新 Git 部署或拉取镜像。

## 锁与事务

更新用两把操作系统文件锁（POSIX `fcntl.flock`），持有进程退出（包括 SIGKILL）时由内核自动释放；文件本身从不删除，不按修改时间或超时判断持有者失效，“持有者是否存活”只看能否取得锁：

- 部署锁 `data/update.lock`：由正在推进更新的进程持有。发起更新的进程取得后，启动监护器时通过继承同一打开文件交给它，因此旧进程退出时锁不会出现空档；监护器在确认或回滚完成后退出即释放。
- 状态锁 `data/update_state.lock`：`update_pending.json` 的每次“读取—核对事务 ID 与预期状态—写入”都在其中完成。持有者暂停多久都不会被他人夺走。

每次更新生成唯一事务 ID，写入 pending 状态并作为监护器参数，监护器再通过 `ELAINABOT_UPDATE_TRANSACTION` 交给新进程。新进程只确认自己的事务；监护器在停止进程或回滚前先把状态从 `awaiting_ws` 原子改为 `rolling_back`，若已被确认则直接退出、不停止任何进程。

仅支持已验证具有可靠跨进程 `flock` 和文件描述符继承语义的部署文件系统。不支持 flock 的文件系统、未验证的 NFS/SMB 等网络文件系统不提供更新器支持；POSIX 平台本身不足以证明文件系统满足条件。部署验收需在同一部署卷验证互斥与锁继承。锁操作报告 `ENOLCK`、`EOPNOTSUPP` 等错误时拒绝获取更新锁，保留事务与备份，不降级为文件时间戳锁；更新接口提示无法获取更新锁，启动恢复记录锁错误。文件系统静默忽略锁或不能可靠传播锁时，一次调用无法自动识别，必须启用前验证。

Windows 没有等价的继承式文件锁交接；检查、更新到最新、指定版本、主人菜单接口与 HTTP start/environment 均在任何锁操作前明确返回“此平台不支持框架更新”（`start.bat` 的框架启动路径保持不变）。

## 接管

状态仍处于进行中、但部署锁无人持有，说明推进它的进程已死。下一次启动（`verify_startup`）或下一次发起更新时取得部署锁后接管：

- 启动前先持久化 `phase=starting_target`。独立启动器在执行目标应用（包括导入）前，持有状态锁核对事务，记录目标 PID、`create_time`、进程组，再 `exec` 应用（保留身份）。即使监护器在 Popen 成功而身份尚未写入时被 SIGKILL，接管与启动器仍按状态锁串行：接管先改状态，迟到的启动器不执行应用；启动器先写身份，接管便可停止它。
- 若监护器死亡、HEAD 正是目标（`awaiting_restart`/`awaiting_ws`），仅目标自身或尚未启动目标的事务允许当前启动进程在 `ws_timeout` 内验证 WS；另一个启动进程不能收养仍存活的旧目标。成功即确认，超时则回滚并重启。
- 其余情况（`switching`、`rolling_back`，或 HEAD 不是目标）一律完成回滚：先按记录的身份停止目标进程组（包括重新挂到其他父进程的组成员），确认非 zombie 成员全部退出，再看 HEAD 实际停在哪里，未回到原 SHA 才 checkout，核对 HEAD 后再写终态；可重复执行。若接管改变了运行中进程的代码，启动时会请求重启。
- 停止前核对 PID、`create_time` 和进程组，不向复用的 PID 发送信号。停止失败或进程组身份无法确认时拒绝 checkout 和终态、保留现场。目标本身发现正在回滚时先请求退出重启，由下一次启动接管，不在自己的运行代码上执行回滚。
- 接管完成后即可正常发起下一次更新。

## 备份与回滚

每次更新在 `data/backup/update-<随机标识>/` 创建私有目录，使用 SQLite backup API 备份框架及扩展目录内的 `.db`、`.sqlite`、`.sqlite3`，包括已提交的 WAL 内容；跳过 Git、虚拟环境、引导缓存及历史备份，拒绝数据库符号链接。备份目录必须解析到部署目录内部；失败清理先核对目录位置和本次创建标识。目录包含数据库相对路径清单和切换前复制的独立监护脚本。

监护脚本不导入目标应用代码。旧进程退出后启动目标应用，默认 90 秒内必须收到应用基于真实连接状态发出的 WS ready/replay_complete 确认；仅 HTTP 健康或 TCP socket 打开不能确认。目标启动即崩溃或 WS 超时，监护器先停止目标进程及其子进程，再切回原 SHA 并重启一次。回滚被本地改动阻止时记为 `rollback_failed`，保留原/目标 SHA 与备份路径供人工处理。

数据库备份保留用于人工恢复，回滚代码不会自动覆盖数据库，避免丢弃更新后收到的数据。当前实现不执行依赖安装或数据库迁移；上线候选应自行保证旧代码可读取其写入的数据。主机掉电或文件系统损坏导致状态文件丢失、进程管理器在监护器之外另行拉起实例，不在保证范围内。

框架版提示确认机器人连接状态。自用版更新结果携带「重启后请确认群成员并使用『群状态 恢复』重建群状态」；监督启动会设置现有 `ELAINABOT_RESTART_RECOVERY=1`，供 #144 的重启恢复卡片复用。

## 信任模型

更新器防的是：更新来源被替换或经过第三方（镜像、代理、URL 重写、同名 remote、额外认证头、凭据助手）；更新到发行分支之外或 CI 未通过的提交；本地导入内容与 GitHub 上 CI 通过的提交不一致；切换中途进程被杀、暂停或并发更新导致的半新半旧、误回滚和锁失效；checkout 时执行部署仓库中的 hook 或 fsmonitor。

更新器不防：已经能修改应用代码、`data/` 或部署仓库对象库的本地程序或用户（它们本就能直接改变运行的代码）；部署仓库中主人自行配置的 checkout 内容过滤器（`filter.*`，如 LFS）；GitHub 账号、仓库或 CI 本身被攻破；依赖安装与数据库迁移。主人本地未提交文件保持原样，只要不与目标改动冲突。

禁用 Git hooks 使用的空目录由进程级 `TemporaryDirectory` 管理，正常退出自动清理；SIGKILL 无法执行退出清理。

## 上游同步

`sync-upstream.yml` 每周一 05:23 UTC 检查 ElainaCore/ElainaBot_v2 main。提议脚本从工作流所在的提交检出。脚本先固定上游提交，与本仓库 main 比较。无新提交即结束。有新提交时，依次查找从 `ElainaCore:main` 和从本仓库预备分支发出的打开 PR，核对两端的仓库、分支和提交后复用。

需要创建 PR 时，由维护者事先在 `xmxxc/QQBotForge` 准备 `sync/upstream-<上游完整 SHA>` 分支并使其指向该上游提交。工作流核对分支后，在发送同仓创建请求前紧接着重查两条路线，优先复用符合条件的打开 PR。若分支尚未准备，工作流会复核 main 并只读模拟合并，在运行摘要中列出提交数量、冲突路径和准备分支的命令。命令仅在目标分支不存在时创建它。预览不运行上游代码，也不代表测试通过。若 main 无法核对或版本已变化，工作流仍会失败。遇到 HTTP 422 时，工作流重查两条路线，复用符合条件的打开 PR。失败日志记录路线、API 状态、可公开的原因类别和后续动作。[#197](https://github.com/xmxxc/QQBotForge/issues/197) 的历史 HTTP 422 发生在创建 PR 时，具体原因仍待证实。

GitHub 的 PR 列表查询和创建是独立请求，API 未提供按两端提交 SHA 跨来源分支执行「查无即建」的原子操作。工作流并发组只覆盖同组运行，外部参与者仍可在两个请求之间用不同来源分支创建 PR。成功创建并核对同仓 PR 后，工作流只读检查一次跨仓候选。若当次读到两个来源均有相同 base 和 head SHA 的打开 PR，日志记录两个 PR 链接、来源和目标分支以及精确 SHA，由维护者协调取舍。当次查询只能观察已经可见的候选。 [GitHub PR API](https://docs.github.com/en/rest/pulls/pulls#list-pull-requests) · [工作流并发组](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency)

遇到合并冲突，由维护者另建解决冲突的 PR 并验证该候选。GitHub 仍在计算可合并性时，工作流有限重查。若仍未确定，则回写待计算状态并跳过合并树 CI，维护者可稍后重新运行。所有同步 PR 都由主人审查后决定是否合并。

仅 proposal/report job 获得 `contents: read` 与 `pull-requests: write`。验证 job 只有 `contents: read`，检出 PR 合并提交，核对两个父 SHA，再叠加固定 CI 资产运行 Ruff/Mypy/Pytest。仓库需允许 GitHub Actions 创建 PR。每次运行都把只读验证结果和精确 SHA 写回 PR。若普通 PR 检查等待批准，请由主人批准运行并核对必需检查。


## 前端维护

上游发布的 web/dist 整体同步。QQBotForge 的更新页源码放在 web/forge，面板仅为内置版本的 Update.js 和 Update.css 提供专用文件。同步后要核对 vendor.js 和 index.js 的导出名，运行更新页测试。

插件市场继续沿用自身历史镜像设置，传输代码已移至 `_market/`；旧 Python 镜像配置读写方法仅作市场兼容，不参与框架更新。

### 应用退出与受管启动的接口

- 独立启动由 `Application.run()` 执行退出和进程替换。嵌入使用 `Application.start()` 或 `BotManager.start()`，宿主继续接收自己的信号，并负责按返回的重启意图决定是否替换进程。
- 应用入口调用 `request_stop()` 或 `request_restart()`。更新器只在完成备份后调用 `begin_update_handoff()` 预留退出权。监护器就绪后调用 `complete_update_handoff()`，恢复原版本后调用 `cancel_update_handoff()`。做退出决定时使用 `poll_restart_request()` 或 `poll_handoff_available()` 接收已到达的停止信号。
- POSIX 独立进程使用同 PID 的 `execve` 重启。在最终检查前，SIGTERM 和 SIGINT 会切回系统默认处理，使进程替换期间的停止信号仍能终止实例。Windows 独立进程会在新控制台启动替代进程，再关闭旧控制台并退出。关闭超时后，由看门狗按当前退出意图执行，已收到的停止请求优先于普通重启。
- 受管模式以部署锁和 `data/update_pending.json` 的事务与进程身份为准，等待更新器的候选确认，并在回滚后核对接管身份。启用自动恢复前，受管模式需在启动业务前完成事务检查，将明确停机记录交给启动、候选和回滚入口，并等待旧实例退出。
