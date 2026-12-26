# ElainaBot v2 插件开发文档

> 开发前，请按 [README.md](../README.md) 完成配置并确认机器人已连接。

## 目录

- [1. 快速开始](#1-快速开始)
- [2. 插件结构与元数据](#2-插件结构与元数据)
  - [2.1 加载规则](#21-加载规则)
  - [2.2 普通插件](#22-普通插件)
  - [2.3 包式插件](#23-包式插件)
  - [2.4 插件元数据](#24-插件元数据)
- [3. 上下文、配置与生命周期](#3-上下文配置与生命周期)
  - [3.1 插件上下文](#31-插件上下文)
  - [3.2 机器人配置](#32-机器人配置)
  - [3.3 生命周期钩子](#33-生命周期钩子)
- [4. 事件与处理器](#4-事件与处理器)
  - [4.1 handler 装饰器](#41-handler-装饰器)
  - [4.2 事件类型](#42-事件类型)
  - [4.3 Event 字段](#43-event-字段)
  - [4.4 拦截、阻断与兜底](#44-拦截阻断与兜底)
- [5. 消息 API](#5-消息-api)
  - [5.1 回复文本与媒体](#51-回复文本与媒体)
  - [5.2 私聊流式消息](#52-私聊流式消息)
  - [5.3 消息类型](#53-消息类型)
  - [5.4 按钮与交互回调](#54-按钮与交互回调)
  - [5.5 Ark 与卡片消息](#55-ark-与卡片消息)
  - [5.6 主动消息](#56-主动消息)
  - [5.7 引用、撤回与返回值](#57-引用撤回与返回值)
  - [5.8 订阅消息](#58-订阅消息)
  - [5.9 Sender 工具方法](#59-sender-工具方法)
  - [5.10 自定义菜单与指令面板](#510-自定义菜单与指令面板)
  - [5.11 Markdown 图片素材](#511-markdown-图片素材)
- [6. 群管理 API](#6-群管理-api)
  - [6.1 权限与接口概览](#61-权限与接口概览)
  - [6.2 显示名接口](#62-显示名接口)
  - [6.3 群资料与本地记录](#63-群资料与本地记录)
  - [6.4 入群申请事件](#64-入群申请事件)
  - [6.5 查询与审批入群申请](#65-查询与审批入群申请)
  - [6.6 群成员管理](#66-群成员管理)
  - [6.7 群禁言](#67-群禁言)
  - [6.8 返回值与错误处理](#68-返回值与错误处理)
- [7. Web 面板扩展](#7-web-面板扩展)
- [8. Image Hosting 模块](#8-image-hosting-模块)
- [9. 模块群生命周期订阅](#9-模块群生命周期订阅)
- [10. 模块连接与会话状态](#10-模块连接与会话状态)
- [9. 调试与运行限制](#9-调试与运行限制)
- [10. 参考实现](#10-参考实现)

---

## 1. 快速开始

在 `plugins/hello/main.py` 中创建插件入口：

~~~python
from core.plugin.decorators import handler


@handler(r'^你好$', name='打招呼', desc='回复一句问候')
async def say_hello(event, match):
    await event.reply('你好！')
~~~

框架启动时会扫描 `plugins/` 下的插件目录并自动加载。保存插件文件后，文件监视器会触发热重载。

| 元素 | 说明 |
| --- | --- |
| `@handler(...)` | 声明消息或事件处理器 |
| `event` | 当前 `core.message.event.Event` 对象 |
| `match` | 正则表达式的 `re.Match` 结果 |
| `event.reply(...)` | 回复当前会话 |
| `event.reply_stream(...)` | 在 QQ 单聊中发送流式回复 |
| `event.send_stream_to_user(...)` | 向指定用户 OpenID 主动发送流式消息 |

`handler` 使用 `search()` 匹配；`^` 和 `$` 可将命令限制为整条消息匹配。

---

## 2. 插件结构与元数据

### 2.1 加载规则

框架只扫描 `plugins/` 下的一级目录，不直接加载 `plugins/` 根目录中的 Python 文件。

| 目录情况 | 加载方式 |
| --- | --- |
| 存在 `main.py` | 作为包式插件加载；新建大型插件必须使用该文件作为入口 |
| 仅存在 `index.py` 或 `app.py` | 兼容加载已有旧插件；新建插件不要采用这两个入口名称 |
| 不存在入口文件 | 加载目录根部所有非下划线开头的 `*.py` 文件 |
| 存在 `requirements.txt` | 加载前自动检查并安装依赖 |
| 目录或文件名以 `_`、`.` 开头 | 扫描时忽略 |

包式插件只自动执行入口文件。需要使用子模块时，应在入口中显式导入。普通插件不会递归扫描子目录。

### 2.2 普通插件

普通插件适合独立命令或少量功能，单文件插件通常位于 `plugins/alone/`：

~~~text
plugins/
└── alone/
    ├── weather.py
    ├── translate.py
    └── requirements.txt    # 可选，目录内插件共享
~~~

### 2.3 包式插件

包式插件适合包含多个业务模块、资源文件或 Web 页面的功能：

~~~text
plugins/
└── my_plugin/
    ├── main.py             # 唯一入口
    ├── handlers/
    │   ├── __init__.py
    │   └── commands.py
    ├── services/
    │   └── client.py
    ├── assets/
    │   └── panel.html
    ├── data/               # 运行数据，不应提交敏感配置
    └── requirements.txt
~~~

入口文件中显式导入注册处理器的子模块：

~~~python
# plugins/my_plugin/main.py
from .handlers import commands  # noqa: F401
~~~

不要在插件目录内自行修改 `sys.path`。包式插件已注册为 `plugins.<插件目录名>` 包，可直接使用相对导入。

### 2.4 插件元数据

在入口模块顶层声明 `__plugin_meta__`。Web 面板会显示受支持的字段：

~~~python
__plugin_meta__ = {
    'name': '我的插件',
    'author': 'YourName',
    'description': '插件功能说明',
    'version': '1.0.0',
    'github': 'https://github.com/example/repo',
    'homepage': 'https://example.com',
    'license': 'MIT',
}
~~~

| 字段 | 说明 |
| --- | --- |
| `name` | 展示名称 |
| `author` | 作者 |
| `description` | 简介 |
| `version` | 插件版本 |
| `github` | 源码仓库 |
| `homepage` | 项目主页 |
| `license` | 许可证 |

未列出的字段会被忽略。普通插件目录包含多个 Python 文件时，元数据取第一个成功加载的模块；包式插件可在入口中统一声明。

---

## 3. 上下文、配置与生命周期

### 3.1 插件上下文

框架在导入插件时注入 `ctx`，用于访问插件目录、持久化数据和 YAML 配置：

~~~python
import core.plugin.context as plugin_context

ctx = plugin_context.ctx

config = ctx.ensure_config({'enabled': True, 'timeout': 30})
ctx.save_data('state.txt', 'ready')
state = ctx.read_data('state.txt')
asset_path = ctx.get_resource_path('assets/panel.html')
~~~

| 方法 | 说明 |
| --- | --- |
| `read_config(filename='config.yaml')` | 读取 `data/` 下的 YAML；不存在或读取失败时返回空字典 |
| `save_config(data, filename='config.yaml', comments=None)` | 保存 YAML，可附带字段注释 |
| `ensure_config(defaults, filename='config.yaml', comments=None)` | 补齐缺少的顶层字段并返回配置 |
| `read_config_async(...)` / `save_config_async(...)` | 配置读写的异步版本 |
| `read_data(...)` / `save_data(...)` | 文本文件读写 |
| `read_data_async(...)` / `save_data_async(...)` | 文本读写的异步版本 |
| `data_exists(filename)` | 判断数据文件是否存在 |
| `list_data()` | 列出 `data/` 下的文件 |
| `get_data_path(filename)` | 返回数据文件绝对路径 |
| `get_resource_path(filename)` | 返回插件资源绝对路径 |

`ensure_config()` 只补齐第一层键，不会递归合并嵌套字典。凭据、Token 和用户数据应保存在 `data/` 中；发布插件前应通过插件自己的忽略规则或打包清单排除敏感数据。

### 3.2 机器人配置

机器人级配置位于 `config/bot.yaml`，通过 `cfg` 读取：

~~~python
from core.base.config import cfg

use_markdown = cfg.get_bot_setting(
    event.appid,
    'message.use_markdown',
    True,
)
bot_config = cfg.get_bot_config(event.appid)
server_port = cfg.get('settings', 'server.port', 5200)
~~~

未 @ 消息由每个机器人配置中的 `non_at_message` 控制：

~~~yaml
non_at_message:
  enabled: true
  group_whitelist: []
  ignore_at_other_bot: true
  ignore_at_other_user: true
  ignore_bot_sender: true
  quiet_at_self: false
  strip_bot_name_at: false
~~~

当 `enabled: false` 时，只有 `group_whitelist` 中的群和声明 `ignore_at_check=True` 的处理器可以响应未 @ 消息。

### 3.3 生命周期钩子

生命周期钩子支持同步和异步函数：

~~~python
import asyncio

from core.plugin.decorators import on_load, on_unload

worker = None


async def run_worker():
    while True:
        await asyncio.sleep(60)


@on_load
async def start_worker():
    global worker
    worker = asyncio.create_task(run_worker())


@on_unload
async def stop_worker():
    if worker:
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass
~~~

| 钩子 | 执行时机 | 常见用途 |
| --- | --- | --- |
| `@on_load` | 插件导入并收集注册项后 | 启动任务、创建客户端、准备缓存 |
| `@on_unload` | 卸载或热重载前 | 取消任务、关闭客户端、注销页面 |

热重载会执行 `on_unload`，因此插件必须释放自己创建的任务、连接和其他外部资源。

---

## 4. 事件与处理器

### 4.1 handler 装饰器

所有装饰器均从 `core.plugin.decorators` 导入：

~~~python
from core.plugin.decorators import handler, interceptor, on_load, on_unload
~~~

`handler` 签名：

~~~text
@handler(
    pattern,
    *,
    name='',
    desc='',
    priority=0,
    owner_only=False,
    group_only=False,
    direct_only=False,
    channel_only=False,
    event_types=None,
    cooldown=0,
    ignore_at_check=False,
    block=False,
    fallback=False,
)
~~~

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `pattern` | 必填 | 正则表达式，使用 `re.DOTALL` 编译并通过 `search()` 匹配 |
| `name` | 函数名 | Web 面板和日志中的处理器名称 |
| `desc` | 空字符串 | 功能描述 |
| `priority` | `0` | 数字越大越先匹配、先执行 |
| `owner_only` | `False` | 消息事件仅允许当前机器人配置的主人触发 |
| `group_only` | `False` | 仅群聊场景 |
| `direct_only` | `False` | 仅私聊场景 |
| `channel_only` | `False` | 仅频道场景 |
| `event_types` | `None` | 只接收指定事件类型 |
| `cooldown` | `0` | 兼容保留字段；分发器不执行冷却 |
| `ignore_at_check` | `False` | 未开启全量消息时也允许匹配未 @ 消息 |
| `block` | `False` | 命中后停止收集后续低优先级处理器 |
| `fallback` | `False` | 只在普通处理器未命中后参与匹配；也可传入 `Callable[[Event], bool]` |

`owner_only` 属于消息分发权限。生命周期事件和其他非消息事件走快速分发路径，不应把 `owner_only` 当作这类事件的授权校验。

### 4.2 事件类型

事件常量位于 `core.message.event`：

~~~python
from core.message.event import GROUP_JOIN_REQUEST


@handler(r'.*', event_types=[GROUP_JOIN_REQUEST], group_only=True)
async def on_join_request(event, match):
    ...
~~~

| 分类 | 常量 | 含义 |
| --- | --- | --- |
| 群消息 | `GROUP_AT_MESSAGE_CREATE` | 群聊 @ 机器人消息 |
| 群消息 | `GROUP_MESSAGE_CREATE` | 群聊全量消息 |
| 私聊 | `C2C_MESSAGE_CREATE` | 单聊消息 |
| 频道 | `AT_MESSAGE_CREATE` | 频道 @ 机器人消息 |
| 频道 | `MESSAGE_CREATE` | 频道公开消息 |
| 频道 | `DIRECT_MESSAGE_CREATE` | 频道私信 |
| 交互 | `INTERACTION_CREATE` | 按钮或其他交互回调 |
| 群生命周期 | `GROUP_ADD_ROBOT` / `GROUP_DEL_ROBOT` | 机器人加入或退出群 |
| 群生命周期 | `GROUP_MEMBER_ADD` / `GROUP_MEMBER_REMOVE` | 用户加入或退出群 |
| 群管理 | `GROUP_JOIN_REQUEST` | 用户提交入群申请 |
| 群状态 | `GROUP_MSG_REJECT` / `GROUP_MSG_RECEIVE` | 群拒绝或恢复接收消息 |
| 好友 | `FRIEND_ADD` / `FRIEND_DEL` | 添加或删除机器人好友 |
| 订阅 | `SUBSCRIBE_MESSAGE_STATUS` | 用户开启或关闭消息订阅 |

没有设置 `event_types` 的处理器会参与所有已分发事件的匹配。`MESSAGE_REACTION_ADD`、`MESSAGE_REACTION_REMOVE` 和 `GUILD_UPDATE` 只由框架记录，不会分发给插件处理器。

每个机器人可在面板“机器人配置 → 消息处理”开启“回调事件需显式订阅”（`message.interaction_explicit_only`）。默认 `false`，回调无需显式声明，沿用上述匹配规则；开启后，`INTERACTION_CREATE` 仅交给当前处理器的 `event_types` 显式包含该事件的入口，同插件的其他处理器不会继承订阅。普通消息和其他事件的规则不变，保存配置后对后续事件生效。

### 4.3 Event 字段

常用字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `event.appid` | `str` | 当前机器人 AppID |
| `event.event_type` | `str` | 事件类型 |
| `event.event_id` | `str` | 事件 ID |
| `event.message_id` | `str` | 消息 ID |
| `event.message_type` | `int 或 None` | 平台消息内容类型，如复合消息为 `103` |
| `event.ark_data` | `dict` | 平台 Ark 消息数据，包含 `ark_type`、`ark_name`、`fields` 等；缺省为 `{}` |
| `event.ark_type` | `str` | `ark_data.ark_type`，如图片为 `picture`；缺省为空字符串 |
| `event.user_id` | `str` | 按身份配置转换后的用户 ID |
| `event.raw_user_id` | `str` | 当前场景的原始标识。群消息中通常为群成员 OpenID |
| `event.user_openid` | `str` | 单聊发送者的用户 OpenID，或退群事件提供的用户 OpenID |
| `event.union_openid` | `str 或 None` | 跨机器人统一用户 ID，可能为空 |
| `event.username` | `str` | 用户昵称，未提供时为空字符串 |
| `event.avatar` | `str` | 发送者头像 URL，来自 `d.author.avatar`，缺失或类型无效时为空字符串 |
| `event.member_nickname` | `str` | 群内的用户昵称，未提供时为空字符串 |
| `event.group_id` | `str 或 None` | 群 OpenID |
| `event.union_group_openid` | `str` | 跨机器人统一群 ID，来自 `d.union_group_openid`；未提供时为空字符串 |
| `event.guild_id` | `str 或 None` | 频道服务器 ID |
| `event.channel_id` | `str 或 None` | 频道 ID |
| `event.content` | `str` | 供处理器匹配的文本 |
| `event.raw_content` | `str` | 原始消息文本 |
| `event.attachments` | `list` | 消息顶层附件列表 |
| `event.image_url` | `str 或 None` | 顶层 `attachments` 中的首个图片地址 |
| `event.msg_elements` | `list` | 平台原始消息元素 |
| `event.parallel_message` | `dict` | 复合消息数据，子消息位于 `msg_nodes`；无数据时为空字典 |
| `event.member_role` | `str` | 发送者群身份，如 `admin`、`owner` |
| `event.bot_member_role` | `str` | mentions 中解析出的机器人群身份 |
| `event.message_reference_id` | `str` | 当前消息可引用的 REFIDX |
| `event.interaction_data` | `dict 或 None` | 交互回调数据 |
| `event.subscribe_results` | `list` | 订阅状态变化结果 |
| `event.raw` | `dict 或 None` | 原始事件载荷；处理链结束后可能被释放 |
| `event.error` | `dict 或 None` | 上一次媒体上传失败响应 |

单聊中，`event.user_openid` 优先取 `author.user_openid`，缺失时取 `author.id`。启用 `dedup.enabled` 后，单聊还会按发送者和 `message_scene.ext` 中的 `msg_idx` 去重。

`GROUP_MEMBER_REMOVE` 的 `event.raw_user_id` 优先读取 `member_openid`，供群成员管理使用。平台另有提供 `user_openid` 时，可通过 `event.user_openid` 获取，缺失时为空字符串。

群消息、群交互和群生命周期事件可用 `event.union_group_openid` 跨机器人关联同一群。回复、撤回、媒体上传和群管理使用当前机器人的 `event.group_id`。

群 @ 消息、群全量消息和单聊消息支持通过 `event.ark_type` 识别 Ark 图片。

~~~python
if event.ark_type == 'picture':
    picture_fields = event.ark_data.get('fields')
    print(picture_fields)
~~~

复合消息的 Ark 数据需从 `event.msg_elements` 逐项读取。

入群申请事件额外提供：

| 字段 | 说明 |
| --- | --- |
| `event.join_request_id` | 入群申请 ID |
| `event.apply_at` | 申请时间 |
| `event.apply_source` | 申请来源 |
| `event.invited_by` | 邀请人 OpenID，可能为空 |
| `event.verify_info` | 平台验证信息原始对象 |
| `event.verify_method` | 验证方式，例如 `admin_review_qa` |
| `event.review_qa_list` | 管理员审核问答列表，每项包含 `question` 和 `answer` |
| `event.auto_approved` | 自动审批通过信息；通过策略自动入群时包含 `strategy_id` |

场景与 @ 标识：

| 字段 | 说明 |
| --- | --- |
| `event.is_group` / `is_direct` / `is_channel` | 当前会话场景 |
| `event.is_interaction` | 是否为交互回调 |
| `event.is_lifecycle` | 是否为生命周期事件 |
| `event.is_bot` | 发送者是否为机器人 |
| `event.is_at_self` | 是否 @ 当前机器人 |
| `event.is_at_other_bot` | 是否 @ 其他机器人 |
| `event.is_at_other_user` | 是否 @ 其他用户 |
| `event.is_at_all` | 是否 @ 全体成员 |
| `event.mentions` | 原始 mentions 列表，群场景可读取平台提供的 `member_openid` 和 `member_nickname` |

派生属性和工具：

~~~python
chat_type = event.chat_type  # group / direct / channel / unknown
chat_id = event.chat_id
author_id = event.get('d/author/id')
sender = event.sender
~~~

不要在后台任务中长期保留完整 `event`。需要延迟处理时，复制必要的 ID 和业务字段即可。

### 4.4 拦截、阻断与兜底

拦截器在消息处理器之前执行，返回 `True` 时终止本次消息分发：

~~~python
from core.plugin.decorators import interceptor


@interceptor(priority=100)
async def filter_keywords(event):
    if '违禁词' in (event.content or ''):
        await event.reply('消息包含不可用内容')
        return True
    return False
~~~

多个处理器命中同一条消息时，默认按优先级依次执行。`block=True` 会停止收集后续低优先级处理器：

~~~python
@handler(r'^状态$', name='系统状态', priority=10, block=True)
async def system_status(event, match):
    await event.reply('系统正常')


@handler(r'^状态$', name='业务状态', priority=0)
async def business_status(event, match):
    # 上一个处理器命中并阻断时不会执行
    await event.reply('业务正常')
~~~

`@interceptor(fallback=True)` 在模块消息 Hook 和普通处理器均未处理消息后运行，先于兜底处理器和默认回复。它接收通过群消息接收检查的消息。返回 `True` 时结束分发，返回 `False` 时继续原有兜底路由。

`fallback=True` 适合 AI 对话等兜底处理器。框架会先让普通处理器匹配原文，再匹配自动加上或移除 `/` 的兼容文本；均未命中时才进入兜底阶段：

~~~python
@handler(r'(?s)^(.+)$', name='自然对话', priority=-50, fallback=True)
async def chat(event, match):
    await event.reply(await ask_model(match.group(1)))
~~~

运行时开关可以使用函数形式：

~~~python
@handler(
    r'(?s)^(.+)$',
    fallback=lambda event: bool(ctx.read_config().get('fallback_enabled')),
)
async def conditional_chat(event, match):
    ...
~~~

---

## 5. 消息 API

`event` 会把常用发送方法代理到当前机器人的 `MessageSender`。被动回复优先使用 `event.reply*()`，跨会话或延迟发送使用 `send_to_*()`。

### 5.1 回复文本与媒体

~~~python
await event.reply('Hello!')

await event.reply_image('https://example.com/image.png', '图片说明')
await event.reply_image(image_bytes, '本地图片')
await event.reply_voice('https://example.com/audio.wav')
await event.reply_video('https://example.com/video.mp4')
await event.reply_file('/path/to/report.pdf', '报告', file_name='report.pdf')

# 自动撤回，单位为秒
await event.reply('这条消息将在 5 秒后撤回', auto_delete_time=5)
~~~

`reply()` 的核心参数：

~~~python
await event.reply(
    content=None,
    buttons=None,
    media=None,
    msg_type=None,
    template_name=None,
    template_vars=None,
    prompt_buttons=None,
    auto_delete_time=None,
    skip_suffix=False,
    message_reference_id=None,
    message_reference=None,
    button_font_size=None,
    button_style=None,
    # 其他关键字会合并到平台载荷
)
~~~

媒体方法支持 URL 或 `bytes`；`reply_file()` 还支持本地路径。使用 `target_group_id` 或 `target_user_id` 可将媒体主动发送到其他会话：

~~~python
await event.reply_image(
    image_bytes,
    '日报',
    target_group_id='目标群 OpenID',
)
~~~

媒体上传失败时返回 `None`，原始失败响应会写入 `event.error`。

在 Markdown 正文中使用平台素材图片时，先调用
[`event.sender.upload_media_image()`](#511-markdown-图片素材) 获取引用，
再通过 `event.reply(..., msg_type=2)` 发送。

### 5.2 私聊流式消息

流式消息仅支持 `C2C_MESSAGE_CREATE`。`content_type='text'` 发送普通文本，
`content_type='markdown'` 发送 Markdown；两者都接受文本增量：

~~~python
import asyncio


async def generate_chunks():
    for text in ('正在', '生成', '**Markdown**', ' 回复'):
        await asyncio.sleep(0.3)
        yield text


@handler(
    r'^流式消息$',
    direct_only=True,
    event_types=['C2C_MESSAGE_CREATE'],
)
async def stream_reply(event, match):
    await event.reply_stream(
        generate_chunks(),
        content_type='markdown',  # 普通文本改为 text
    )
~~~

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `chunks` | 必填 | 字符串、同步或异步迭代器；每项可为字符串，或 `{'type': 'delta'/'replace', 'text': '...'}` |
| `content_type` | 机器人配置 | `text` 普通文本；`markdown` Markdown |
| `input_mode` | `replace` | `replace` 每次提交累计正文；`append` 每次只提交新增正文 |
| `min_interval` | `0.25` | 中间分片最小发送间隔，单位秒 |
| `msg_id` / `event_id` | 自动取当前事件 | 显式关联平台消息或事件 |
| `msg_seq` | 自动生成 | 同一条流式消息使用的消息序列号 |
| `is_wakeup` | `False` | 仅主动发送支持，标记召回消息 |

主动发送使用相同参数，但第一个参数为用户 OpenID：

~~~python
await event.send_stream_to_user(
    user_openid,
    generate_chunks(),
    content_type='text',
)
~~~

两个方法都返回结束分片的平台响应；没有正文时返回 `None`。参数错误抛出
`ValueError`，平台发送失败抛出 `RuntimeError`。已发送的正文前缀不能被后续
`replace` 片段修改。

### 5.3 消息类型

文本消息默认根据 `message.use_markdown` 选择 Markdown 或纯文本。单条消息可以强制覆盖：

~~~python
await event.reply('**原样文本**', msg_type=0)
await event.reply('**加粗文本**', msg_type=2)
await event.reply('不附加全局 Markdown 后缀', msg_type=2, skip_suffix=True)
await event.reply(
    '![示例 #208px #320px](https://example.com/image.png)',
    msg_type=2,
    force_verify_image_resource=True,
)
~~~

`force_verify_image_resource=True` 会要求平台在发送前确认 Markdown 图片资源转存成功；任一图片转存失败时，整条消息发送失败。默认关闭，保持原有行为。该参数也适用于 `send_to_group()` 和 `send_to_user()`。

| `msg_type` | 说明 |
| --- | --- |
| `0` | 纯文本 |
| `2` | 原生 Markdown |
| `3` | Ark，由 `reply_ark()` 构建 |
| `7` | 富媒体，由媒体方法构建 |
| `8` | 卡片，由 `reply_card()` 构建 |


### 5.4 按钮与交互回调

按钮使用二维数组表示行和列：

~~~python
buttons = [
    [
        {'text': '打开官网', 'link': 'https://example.com'},
        {'text': '查看状态', 'type': 1, 'data': 'query_status'},
        {'text': '/帮助', 'type': 2, 'data': '/帮助'},
    ],
]

await event.reply('请选择操作', buttons=buttons)
~~~

将按钮的 `group_id` 设为相同值即可启用互斥。

~~~python
buttons = [[
    {'text': '赞👍', 'type': 1, 'data': 'vote_up', 'group_id': 'vote'},
    {'text': '踩👎', 'type': 1, 'data': 'vote_down', 'group_id': 'vote'},
]]
await event.reply('请选择', buttons=buttons)
~~~

按钮字段：

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `id` | 自动编号 | 按整组键盘从 `0` 开始递增；也可显式指定稳定 ID |
| `text` | 空字符串 | 显示文字 |
| `type` | `2` | `0` 跳转、`1` 回调、`2` 输入、`4` 订阅 |
| `data` | 空字符串 | 链接、回调数据或输入内容 |
| `link` | 无 | 链接简写，会覆盖 `type` 和 `data` |
| `show` | `text` | 点击后的显示文字 |
| `style` | `1` | `0` 灰框、`1` 蓝框、`2` 黑框、`3` 红字、`4` 蓝底 |
| `enter` | `False` | 点击后直接发送；开启 `button_enter_to_send` 时，type 2 会转换为回调 |
| `reply` | `False` | 点击后作为引用回复发送 |
| `limit` | 无 | 点击次数限制 |
| `tips` | 无 | 客户端不支持时的提示 |
| `modal` | 无 | 二次确认内容，可传字符串或字典 |
| `subscribe` | 无 | 订阅模板 ID、ID 列表或原生订阅字典 |
| `group_id` | 无 | 相同值的按钮由客户端互斥，框架自动写入最终按钮根级 |

权限字段按以下优先级取第一个：`permission` > `role` > `list` > `admin` > 所有人。平台原生 `action`、`render_data`、`subscribe_data`、`click_limit`、`unsupport_tips` 和 `anchor` 也可直接传入。客户端互斥不代替服务端业务校验。

整组按钮字号：

~~~python
await event.reply(
    '小按钮',
    buttons=buttons,
    button_font_size='small',  # small / middle / large
)

await event.reply(
    '自定义小按钮样式',
    buttons={'rows': buttons, 'style': {'font_size': 'small'}},
)
~~~

扩展 prompt 按钮最多三个：

~~~python
await event.reply('请选择', prompt_buttons=['选项 A', '选项 B'])
await event.reply('请选择', prompt_buttons=[('确认', 1), ('取消', 0)])
~~~

用户点击 `type=1` 的回调按钮后会产生 `INTERACTION_CREATE` 事件，`event.content` 为按钮的 `data`：

~~~python
from core.message.event import INTERACTION_CREATE


@handler(r'^query_status$', event_types=[INTERACTION_CREATE])
async def on_query_status(event, match):
    event.set_callback_code(0)
    await event.reply('状态正常')
~~~

框架默认在 2 秒或分发结束时返回回调码 `0`。确需等待较长处理时，可先调用 `event.set_ack_timeout(seconds)`；通常不需要旧式 `await event.ack_interaction(...)` REST 应答。

开启“回调事件需显式订阅”时，上述 `event_types=[INTERACTION_CREATE]` 仅接收回调。若同一入口还需处理普通消息，使用 `event_types=MESSAGE_TYPES | {INTERACTION_CREATE}`，并从 `core.message.event` 导入这两个常量。`button_enter_to_send` 转换得到的回调也遵循此开关；无人匹配时框架仍正常返回默认 ACK。

### 5.5 Ark 与卡片消息

Ark 简写：

~~~python
await event.reply_ark(23, (
    '列表标题',
    '提示文本',
    [['项目 1'], ['项目 2', 'https://example.com']],
))
~~~

`reply_ark()` 支持模板 `23`、`24` 和 `37`，元组字段顺序由对应模板定义。

卡片消息 `msg_type=8`：

~~~python
await event.reply_card('tuwen', (
    '标题',
    '描述',
    'https://example.com/image.png',
    'https://example.com',
))
~~~

传入字典时，数据会写入 `card.content`。

### 5.6 主动消息

~~~python
ok, data, payload = await event.send_to_group(group_id, '群通知')
ok, data, payload = await event.send_to_user(user_id, '私聊通知')
ok, data = await event.send_to_channel(channel_id, '频道通知')

ok, data = await event.send_image('group', group_id, image_bytes, '图片通知')
~~~

`send_to_group()` 和 `send_to_user()` 支持 `buttons`、`media`、`msg_type`、`skip_suffix`、`message_reference_id` 等消息载荷参数。传入 `msg_id` 或 `event_id` 时，会关联已有消息或事件。

没有 `event` 的定时任务应通过公开应用对象获取 Sender：

~~~python
from core.application import get_app

app = get_app()
bot = app.get_bot(appid) if app else None
if bot:
    await bot.sender.send_to_group(group_id, '定时通知')
~~~

不要依赖 `_bot_manager_ref`、`_bots` 等私有属性。

### 5.7 引用、撤回与返回值

引用消息需要 REFIDX，而不是普通平台消息 ID：

~~~python
# 引用用户当前消息
await event.reply(
    '引用回复',
    message_reference_id=event.message_reference_id,
)

# 引用机器人刚发送的消息
data = await event.reply('第一条')
ref_id = (data or {}).get('ext_info', {}).get('ref_idx', '')
if ref_id:
    await event.reply('第二条', message_reference_id=ref_id)
~~~

需要完全控制引用对象时，可传 `message_reference={...}`，其优先级高于 `message_reference_id`。

撤回消息：

~~~python
await event.recall()
await event.recall(message_id='平台消息 ID')
~~~

| 方法 | 返回值 |
| --- | --- |
| `reply()`、`reply_image()`、`reply_ark()` 等 | 平台响应字典；失败为 `None` |
| `reply_stream()` / `send_stream_to_user()` | 最终分片的平台响应字典；无正文时为 `None` |
| `send_to_group()` / `send_to_user()` | `(ok, data, payload)` |
| `send_to_channel()` | `(ok, data)` |
| `send_wakeup()` | `(ok, 消息 ID 或失败原因)` |

平台响应中的常用字段为 `data['id']` 和 `data['ext_info']['ref_idx']`。

#### 发送前检查 `send_check`

敏感内容（账号、密码、受限目录等）在等待期间可能已失效。`reply()`、`send_to_group()`、`send_to_user()`、`send_to_channel()` 和 `sender.post_json()` 接受 `send_check=<同步函数>`：

~~~python
data = await event.reply(credentials, send_check=lambda: still_allowed(event))
if isinstance(data, dict) and data.get('send_check') == 'blocked':
    # 未发出敏感内容; attempted 为 True 时此前已进入过一次业务请求, 结果未知
    await event.reply('授权已变化，请重新查询')  # 通知不带检查
~~~

- 执行位置：`before_send` 全部钩子、HTTP 客户端准备、token 锁等待与刷新都完成后，紧挨每次消息业务 HTTP 请求之前执行；两者之间没有 `await`。取 token 的请求不算消息发送。
- 绑定方式：检查只作为调用参数传递，不进入 `before_send` 数据、平台载荷或日志，钩子复制、移除 `event` 或改写数据不会丢失检查；嵌套发送、其他并发请求和其他 Bot 不继承它。
- 失败关闭：返回假值、抛出异常、不可调用或返回可等待对象（异步函数）都会拦截。日志只记录异常类型，不记录异常内容。
- 拦截结果：`reply()` 返回、`send_to_*()` / `post_json()` 的 `data` 为 `{'code': -1, 'message': ..., 'send_check': 'blocked', 'attempted': bool}`。`code` 为 `-1`（与网络异常相同，结果未知），不是平台明确拒绝，不应据此改发其他内容。拦截时不触发 `send_failed`、`after_send`、`api_error` 模板，也不写入错误日志。
- 重试：token 失效重试和网络重试前都会再次检查；此时拦截返回 `attempted=True`，表示此前的请求已发出、结果未知。请求进入 HTTP 客户端后无法撤回。
- 未传 `send_check` 时行为不变。图片、媒体、Ark、卡片和流式消息暂不支持该参数，传入会抛出 `TypeError`。覆写了 `post_json(endpoint, payload)` 的旧子类只在传入检查时抛出 `TypeError`，不会发送。

### 5.8 订阅消息

订阅按钮必须附加在 Markdown 消息上，并使用真实有效的模板 ID：

~~~python
template_id = '102134274_1749040268'
buttons = [[{
    'id': 'subscribe_report',
    'text': '订阅日报',
    'show': '已订阅',
    'subscribe': template_id,
    'modal': {
        'content': '确认订阅日报？',
        'confirm_text': '确认',
        'cancel_text': '取消',
    },
}]]

await event.reply('日报订阅', buttons=buttons, msg_type=2)
~~~

状态变化会产生 `SUBSCRIBE_MESSAGE_STATUS` 事件，结果位于 `event.subscribe_results`。框架会自动记录目标、模板和 `subscribe_id`。

发送订阅消息时必须带上对应 `subscribe_id`，否则会按普通主动消息处理：

~~~python
records = bot.log_service.subscribe_get_by_target(group_id)
record = next(
    (item for item in records if item['template_id'] == template_id),
    None,
)

if record:
    ok, data, payload = await event.send_to_group(
        group_id,
        '日报已生成',
        subscribe_id=record['subscribe_id'],
    )
    if ok and record['sub_type'] == 'once':
        await bot.log_service.subscribe_consume(template_id, group_id)
~~~

### 5.9 Sender 工具方法

不属于普通回复流程的能力通过 `event.sender` 调用：

~~~python
url = await event.sender.get_share_link(callback_data='source_plugin')

size = await event.sender.get_image_size(image_bytes)
# {'width': 1920, 'height': 1080, 'px': '#1920px #1080px'}

file_info = await event.sender.upload_media(
    event,
    file_bytes,
    file_type=1,  # 1 图片、2 视频、3 语音、4 文件
    file_name='image.png',
)

member = await event.sender.get_group_member(group_id, member_openid)
bot_member = await event.sender.get_bot_member(group_id)

ok, result = await event.send_wakeup(user_id, '召回提示')
ok, result = await event.sender.force_wakeup(user_id, '强制召回')
~~~

`get_share_link()` 需要 1–32 个字符的 `callback_data`。成功返回分享链接，参数无效或请求失败时返回 `None`。

`get_user_info()` 按用户 OpenID 查询资料。示例插件中的主人指令为 `用户资料 <openid>`。

~~~python
profile, error = await event.sender.get_user_info(user_openid, return_error=True)
if profile is not None:
    print(profile.get('username'), profile.get('avatar'), profile.get('allow_proactive_msg'))
else:
    print(error)
~~~

成功返回昵称、头像原图地址和主动消息接收状态。用户绑定第三方应用时，平台也会返回 `union_openid`。查询失败默认返回 `None`，传 `return_error=True` 可获取错误详情。

未建立好友关系时返回 `40184001`，接口限频为 10 QPS。[QQ 用户基本信息接口](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_info.get.html)

### 5.10 自定义菜单与指令面板

自定义菜单仅在单聊窗口生效，更新会覆盖完整配置：

~~~python
menu, error = await event.sender.get_global_menu(return_error=True)

ok, response = await event.sender.update_global_menu({
    'items': [
        {'type': 'send_message', 'name': '帮助', 'send_message': '/help'},
        {'type': 'link', 'name': '官网', 'link': 'https://example.com'},
    ],
})
~~~

菜单字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `items` | `list[MenuItem]` | 一级菜单，最多 10 项 |
| `MenuItem.name` | `str` | 按钮名称，最多 10 个字符 |
| `MenuItem.type` | `str` | `send_message`、`link`、`switch` 或 `menu` |
| `send_message` | `str` | `send_message` 类型填入聊天框的内容 |
| `link` | `str` | `link` 类型的 HTTPS 地址 |
| `switch` | `dict` | `{'switch_id': str, 'default': bool}` |
| `sub_menu_items` | `list[SubMenuItem]` | `menu` 类型的子菜单，最多 5 项 |
| `SubMenuItem` | `dict` | 支持 `name`、`type`、`send_message`、`link`；不可继续嵌套 |

菜单方法：

| 方法 | 参数 | 返回值 |
| --- | --- | --- |
| `get_global_menu(return_error=False)` | `return_error=True` 可取得错误详情 | 数据或 `None`；详细模式为 `(data, error)` |
| `update_global_menu(menu=None)` | `menu` 为完整菜单；`None` 清空菜单 | `(ok, response)` |

指令面板支持 `c2c`、`group`、`channel`、`dm`：

~~~python
page = await event.sender.get_panels('group', limit=20)
panel = {
    'items': [
        {'type': 'command', 'name': '/签到', 'desc': '每日签到'},
    ],
    'remark': '群聊常用指令',
}

ok, response = await event.sender.create_panel(
    'group',
    panel,
    target_type='specific',
    group_openids=[event.group_id],
)
~~~

面板方法：

| 方法 | 参数 | 返回值 |
| --- | --- | --- |
| `get_panels(scope, cursor='', limit=20, return_error=False)` | `scope` 必填；`limit` 最大 50 | 分页数据或错误元组 |
| `create_panel(scope, panel, target_type='all', ...)` | 指定范围时传 `user_openids` 或 `group_openids` | `(ok, response)` |
| `get_panel(panel_id, return_error=False)` | `panel_id` 必填 | 详情或错误元组 |
| `update_panel(panel_id, panel)` | 覆盖 `items` 和 `remark` | `(ok, response)` |
| `delete_panel(panel_id)` | `panel_id` 必填 | `(ok, response)` |
| `update_panel_targets(panel_id, op, ...)` | `op` 为 `add` 或 `del` | `(ok, response)` |

`panel` 与指令项字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `panel.items` | `list[PanelItem]` | 面板元素，最多 20 项 |
| `panel.remark` | `str` | 开发者备注，最多 255 个字符，不展示给用户 |
| `PanelItem.type` | `str` | `command` 指令或 `link` 链接 |
| `PanelItem.name` | `str` | 名称；指令类型点击后会填入聊天框 |
| `PanelItem.desc` | `str` | 展示说明，最多 30 个字符 |
| `PanelItem.only_admin` | `bool` | 是否仅群或频道管理员可用 |
| `PanelItem.link` | `str` | 仅 `link` 类型使用 |

范围参数：

| 参数 | 说明 |
| --- | --- |
| `scope` | `c2c` 单聊、`group` 群聊、`channel` 文字子频道、`dm` 频道私信 |
| `target_type` | `all` 全局；`specific` 指定对象，仅支持 `c2c` 和 `group` |
| `user_openids` | 单聊指定用户列表，单次最多 20 个 |
| `group_openids` | 群聊指定群列表，单次最多 20 个 |

修改关联对象：

~~~python
ok, response = await event.sender.update_panel_targets(
    panel_id,
    'add',  # add 添加，del 移除
    group_openids=['group_openid'],
)
~~~

查询方法默认失败返回 `None`；需要错误详情时传 `return_error=True`。写操作
统一返回 `(ok, response)`。

### 5.11 Markdown 图片素材

`event.sender.upload_media_image()` 将图片上传为 QQ 素材，返回 Markdown 正文可用的 `qqbot-media://` 引用，无需配置图床。

**一键上传并回复**

~~~python
image = await event.sender.upload_media_image('data/chart.png')
if image:
    await event.reply(f"![统计图]({image['url']})", msg_type=2)
~~~

方法参数：

- `image`：本地文件路径（`str` 或 `pathlib.Path`），或图片字节（`bytes`、`bytearray`、`memoryview`）。
- `file_name=None`：路径上传默认使用原文件名；字节上传默认根据图片格式生成名称，如 `image.png`。
- `content_type=None`：默认根据图片格式识别；显式指定时必须与图片格式、文件扩展名一致。
- `return_error=False`：默认成功返回素材字典，失败返回 `None`。设为 `True` 时返回 `(image, None)` 或 `(None, error)`。

支持 1 字节至 10 MB 的 PNG、JPEG、GIF、WebP 图片。相对路径以框架的工作目录为准。
要读取插件自带的图片，可传入 `Path(__file__).resolve().parent / 'assets' / 'chart.png'`（先 `from pathlib import Path`）。

传入图片字节并处理失败：

~~~python
image, error = await event.sender.upload_media_image(
    image_bytes,
    file_name='chart.png',
    return_error=True,
)
if error:
    print(error)  # 平台错误响应，或包含 code、message 的框架错误
else:
    await event.reply(f"![统计图]({image['url']})", msg_type=2)
~~~

成功返回的素材字典包含以下字段。

- `image_id`：素材 ID，用于删除素材。
- `url`：`qqbot-media://image/v1/...` 引用，用于 Markdown 图片语法。
- `ttl`：平台返回的有效期秒数。
- `preview_url`：临时预览地址。

此方法的错误详情通过 `return_error=True` 读取，`event.error` 不记录素材上传错误。

**100 张额度与自动清理**

每个机器人最多保存 100 张有效素材。上传前若已满额，框架按 `created_at` 删除最早上传的一张，再上传新图。

同一 `MessageSender` 实例串行处理一键上传，先校验图片，再清理旧素材。查询或删除失败会中止上传。旧素材删除后，上传失败也无法恢复。

**分页查询与手动删除**

`get_media_images(cursor='', return_error=False)` 返回当前页字典，包含 `images`、
`next_cursor` 和 `total`。`images` 内的每项包含 `image_id`、`url`、`file_name`、
`preview_url`、`created_at`、`expires_at`；时间字段为 Unix 秒级时间戳。
`next_cursor` 为空字符串时已到末页，`total` 为平台返回的有效素材总数。

下面的写法遍历全部分页，并在失败时保留已读取的结果：

~~~python
images = []
cursor = ''
while True:
    page, error = await event.sender.get_media_images(cursor=cursor, return_error=True)
    if error:
        print(error)
        break
    images.extend(page['images'])
    cursor = page['next_cursor']
    if not cursor:
        break
~~~

查询失败默认返回 `None`；`return_error=True` 时成功返回 `(page, None)`，
失败返回 `(None, error)`。删除方法返回 `(ok, response)`：

~~~python
ok, response = await event.sender.delete_media_image(image_id)
if not ok:
    print(response)
~~~

预览地址过期后需重新查询。复用素材时保存 `image_id` 和 `url`，仅所属机器人可用。每次成功发送该素材后，有效期续为 90 天。删除只影响后续发送。

**底层上传接口**

需要自行控制上传流程时，Sender 也提供：

- `prepare_media_image(file_name, file_size, content_type, md5, sha1)`：申请上传任务。
  `file_size` 为字节数，`md5` 为 32 位十六进制字符串，`sha1` 为 40 位十六进制字符串。
  成功响应包含 `upload_id`、`presigned_url`、`expires_in`。
- `complete_media_image(upload_id, md5)`：确认直传完成，成功响应为素材字典。

两个底层方法均返回 `(ok, response)`，调用方负责向 `presigned_url` 发送二进制
`PUT`，并使用与申请一致的 `Content-Type`。
接口字段以[官方素材管理文档](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/material-management.html)为准。

---

## 6. 群管理 API

### 6.1 权限与接口概览

以下接口用于读取群资料、管理群成员、处理入群申请和设置群禁言。平台会校验机器人权限。

| 方法 | 用途 | 返回值 |
| --- | --- | --- |
| `get_group_record(group_id)` | 读取本地完整群记录，不调用平台接口 | 字典或 `None` |
| `get_group_info(group_id, return_error=False)` | 查询群基本信息并保存群名称、人数、简介、分类和标签 | 数据、`None` 或错误元组 |
| `get_group_bot_state(group_id, return_error=False)` | 获取机器人群身份与消息权限并保存 | 数据、`None` 或错误元组 |
| `refresh_group_info(group_id)` | 并发刷新群资料和机器人状态 | 汇总字典 |
| `get_group_members(group_id, cursor='', return_error=False)` | 分页获取群成员列表（每页最多 30 条） | 分页数据、`None` 或错误元组 |
| `get_group_member(group_id, member_id)` | 获取指定群成员信息（也可用关键字 `member_openid`） | 字典或 `None` |
| `batch_remove_group_members(group_id, member_openids, add_to_member_blacklist=False)` | 批量移除群成员（最多 20 人） | `(ok, response)` |
| `get_group_member_blacklist(group_id, cursor='', limit=20, return_error=False)` | 分页查询群黑名单 | 分页数据、`None` 或错误元组 |
| `operate_group_member_blacklist(group_id, op, member_openids)` | 添加或移出群黑名单（最多 20 人） | `(ok, response)` |
| `get_group_join_requests(group_id, cursor='', limit=20, return_error=False)` | 分页查询入群申请 | 分页数据、`None` 或错误元组 |
| `review_group_join_request(...)` | 通过或拒绝入群申请 | `(ok, response)` |
| `get_group_restrict_chat_setting(group_id, return_error=False)` | 查询全员和成员禁言状态 | 数据、`None` 或错误元组 |
| `set_group_member_mute(group_id, members)` | 批量设置或解除成员禁言 | `(ok, response)` |

平台接口有调用频率限制。

### 6.2 显示名接口

框架会在消息发送者和 `mentions[]` 中观察到成员名字时写入当前 Bot 的
`data.db`，后续观察到改名会更新为最新的清洗后名字。名字在正式消息入口、
生命周期等待和 `before_event` 异步 hook 之前按观察顺序入队，避免旧事件后完成时覆盖新名。
生命周期准备仍先保存原生身份，名字沿用配置中的 union ID 映射；hook 仍可接管或转换事件。
写入沿用后台 `db_queue`，不会让消息处理等待数据库提交。

接口集中在 `core.display`，插件和模块不需要依赖私有的 BotManager 引用；宿主代码也可通过
`Application.display_member` / `Application.display_group` 使用同一实现。插件或模块可直接导入以下异步只读接口：

~~~python
from core.display import display_group, display_member

member = await display_member(event.appid, member_id)
group = await display_group(event.appid, event.group_id)
~~~

成员返回 `名字（…原生 ID 后四位）`，群返回群名；没有记录时分别降级为
`未知成员（…后四位）` 和 `未知群（…后四位）`。群名缺失时接口会按需调用一次
`get_group_info` 尝试补齐，平台请求失败仍返回降级文本。同一 Bot 的同一群
空名或失败会负缓存 5 分钟（每个 Bot 最多 1024 项），同时进行的补查合并为一次。
每次显示仍先读本地记录，所以负缓存期间观察并写入的新群名立即可读；
显式调用 `get_group_info` 不受显示接口负缓存限制。单个显示调用取消不会取消共用补查。

**输出安全契约：** `format_member` / `format_group` / `display_member` / `display_group`
返回可直接拼进 QQ Markdown 或纯文字消息的普通文本。名字先去掉换行、控制字符、
零宽及双向控制符并限制为 64 字符，再把 ASCII 标点换成对应全角字符。
例如 `**主人** <@123>` 显示为 `＊＊主人＊＊ ＜＠123＞`，`@全体` 显示为 `＠全体`，
`https://example.com` 显示为 `https：／／example．com`。这同时中和 Markdown、
提及、显式链接和裸链接，纯文字路径也不会出现反斜杠转义残留。普通名字和 ID 尾号格式保持不变。

`clean_display_name` 只用于存储规范化，保留原始标点，不能代替上述安全消息接口。
本接口没有提供额外的原始名字查询；后台页面如直接读取存储名字，必须使用模板自动 HTML
转义或 DOM 的文本接口。消息显示文本也不应当作 HTML 插入。

显示名只用于消息展示，不能用于身份、
授权或权限判断；所有身份关联和权限逻辑必须继续使用原生 ID。

### 6.3 群资料与本地记录

读取 `data.db` 中已有群记录，不产生平台请求：

~~~python
group = await event.get_group_record(event.group_id)
if group:
    print(group['group_name'], group['group_member_num'], group['is_admin'])
~~~

返回字段：

| 字段 | 说明 |
| --- | --- |
| `group_id` / `group_name` | 群 OpenID 和群名称 |
| `users` / `group_member_num` | 已保存的成员列表和群人数 |
| `group_finger_memo` / `group_class_text` | 已保存的群简介和群分类，缺失时为空字符串 |
| `group_tags` | 已保存的群标签列表，缺失时为空列表 |
| `is_admin` | 机器人是否为群主或管理员 |
| `is_full_access` | 是否接收群全量消息 |
| `allow_proactive_msg` | 是否允许主动推送 |
| `in_group` | 机器人是否仍在群内 |

旧插件若直接读取 `groups_users.users`，请改用下方群成员接口。`get_group_record()` 仍返回 `users` 列表，成员条目已移除旧的 `value` 字段。

#### 群成员读取接口（推荐，插件不必知道表结构）

接口位于每个机器人自己的 `bot.log_service`：

| 接口 | 返回 | 用途 |
| --- | --- | --- |
| `group_member_entries(_sync)(group_id, limit=None)` | 成员条目列表 | 需要完整成员资料时使用 |
| `group_member_ids(_sync)(group_id, exclude_bots=True, roles=None, limit=None)` | 成员 ID 列表 | 抽人、统计和筛选 |
| `group_admin_ids_sync(group_id)` | 管理员与群主 ID 列表 | 群管判断 |
| `group_member_roles(_sync)(group_id)` | `{user_id: {role?, is_bot?}}` | 角色或机器人标记 |
| `group_member_count(_sync)(group_id)` | 成员数量 | 人数统计 |
| `group_last_active_map_sync(limit, offset=0)` | 群活跃日期列表 | 跨群筛选不活跃群 |

~~~python
ls = bot.log_service            # 各机器人一个 data.db
ids = ls.group_member_ids_sync(event.group_id, limit=3)
admins = ls.group_admin_ids_sync(event.group_id)
roles = ls.group_member_roles_sync(event.group_id)
~~~

在工作线程使用 `_sync` 方法，在异步处理器里 `await` 对应的无后缀方法。
直接读库时，成员查 `group_members`（每人一行，`extra` 存额外字段），机器人账号查 `bots`。

刷新平台数据：

~~~python
result = await event.sender.refresh_group_info(event.group_id)
print(result['group_info'], result['bot_state'], result['errors'])
~~~

接口识别到群无效或机器人已退群时，会同步修正本地群记录。

跨应用群 OpenID 可从 `result['group_info']`、`get_group_info()` 的响应或 `event.union_group_openid` 读取。群资料表只保存当前应用的群 OpenID 和其他群资料字段。

### 6.4 入群申请事件

监听入群申请事件：

~~~python
from core.message.event import GROUP_JOIN_REQUEST
from core.plugin.decorators import handler


@handler(r'.*', event_types=[GROUP_JOIN_REQUEST], group_only=True)
async def on_join_request(event, match):
    print(event.group_id, event.raw_user_id, event.join_request_id)
    for item in event.review_qa_list:
        print(item.get('question', ''), item.get('answer', ''))
~~~

### 6.5 查询与审批入群申请

分页查询申请列表：

~~~python
page, error = await event.sender.get_group_join_requests(
    event.group_id,
    limit=20,
    return_error=True,
)
if page:
    print(page['list'], page['next_cursor'])
~~~

入群申请的 `limit` 会被限制在 1 到 50 之间；`next_cursor` 为空表示已到最后一页。

通过申请：

~~~python
ok, response = await event.sender.review_group_join_request(
    event.group_id,
    member_openid,
    'approve',
    join_request_id=join_request_id,
)
~~~

拒绝申请，可选填写理由并加入群成员黑名单：

~~~python
ok, response = await event.sender.review_group_join_request(
    event.group_id,
    member_openid,
    'decline',
    join_request_id=join_request_id,
    reject_reason='不符合入群要求',
    add_to_member_blacklist=True,
)
~~~

`op` 仅支持 `approve` 和 `decline`。`reject_reason` 与 `add_to_member_blacklist` 只在拒绝时写入请求。

### 6.6 群成员管理

分页获取群成员列表，每页由平台固定最多返回 30 条：

~~~python
page, error = await event.sender.get_group_members(
    event.group_id,
    cursor='',
    return_error=True,
)
if page:
    for member in page['members']:
        print(member['member_openid'], member['username'], member['member_role'])
    next_cursor = page['next_cursor']
~~~

成功调用会按 `member_openid` 将本页成员合并到 `group_members`，保留已有成员并更新平台返回字段。

获取单个成员详情：

~~~python
member = await event.sender.get_group_member(event.group_id, member_openid)
~~~

批量移除接口的请求体包含 `member_openids`。传入 `add_to_member_blacklist=True` 时，框架也在同一次请求中发送该选项。

~~~python
ok, response = await event.sender.batch_remove_group_members(
    event.group_id,
    [member_openid],
    add_to_member_blacklist=True,
)
~~~

`40103012` 需要群主开启群内移除权限。`40103011` 需要在 QQ 机器人管理端开启权限。[QQ 批量移除群成员接口](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_batch_remove_members.post.html)

查询群黑名单：

~~~python
blacklist, error = await event.sender.get_group_member_blacklist(
    event.group_id,
    limit=20,
    return_error=True,
)
if blacklist:
    print(blacklist['users'], blacklist['next_cursor'])
~~~

添加或移出黑名单时，`op` 传 `add` 或 `del`，单次最多 20 个成员：

~~~python
ok, response = await event.sender.operate_group_member_blacklist(
    event.group_id,
    'add',
    [member_openid],
)
~~~

### 6.7 群禁言

查询全员禁言规则和成员禁言列表：

~~~python
setting, error = await event.sender.get_group_restrict_chat_setting(
    event.group_id,
    return_error=True,
)
if setting:
    print(setting.get('global_rule'), setting.get('members'))
~~~

成员禁言通过 `members` 列表批量提交，单次最多 20 人：

| 字段 | 说明 |
| --- | --- |
| `op` | `add` 添加、`update` 更新、`del` 解除 |
| `member_openid` | 目标成员 OpenID |
| `mute_expire_at` | 带时区的 ISO 8601 到期时间；解除禁言时不需要 |

设置禁言：

~~~python
from datetime import datetime, timedelta

minutes = 30
expire_at = (
    datetime.now().astimezone() + timedelta(minutes=minutes)
).isoformat(timespec='seconds')

members = [{
    'op': 'add',
    'member_openid': member_openid,
    'mute_expire_at': expire_at,
}]
ok, response = await event.sender.set_group_member_mute(event.group_id, members)
~~~

解除禁言：

~~~python
members = [{'op': 'del', 'member_openid': member_openid}]
ok, response = await event.sender.set_group_member_mute(event.group_id, members)
~~~

### 6.8 返回值与错误处理

查询方法默认失败返回 `None`。需要展示或记录具体原因时，传入 `return_error=True`：

~~~python
data, error = await event.sender.get_group_info(
    event.group_id,
    return_error=True,
)
if error:
    ctx.log.warning('获取群资料失败：%s', error)
~~~

写操作返回 `(ok, response)`：

~~~python
ok, response = await event.sender.set_group_member_mute(event.group_id, members)
if not ok:
    ctx.log.warning('设置禁言失败：%s', response)
~~~

---

## 7. Web 面板扩展

插件可以注册自定义页面：

~~~python
from core.plugin.decorators import on_unload
from core.plugin.web_pages import register_page, unregister_page


register_page(
    key='my-plugin',
    label='我的插件',
    source='plugin',
    source_name='my_plugin',
    html_file=ctx.get_resource_path('assets/panel.html'),
    icon='settings',
)


@on_unload
def cleanup_page():
    unregister_page('my-plugin')
~~~

`key` 必须全局唯一。在 `on_unload` 中调用 `unregister_page()` 注销页面。

插件 HTTP 路由必须以 `/api/ext/` 开头：

~~~python
from aiohttp import web
from core.plugin.web_pages import register_route


@register_route('GET', '/api/ext/my-plugin/status')
async def status(request):
    return web.json_response({'ok': True})


@register_route('POST', '/api/ext/my-plugin/callback', auth=False)
async def callback(request):
    body = await request.json()
    return web.json_response({'received': bool(body)})
~~~

| 参数 | 说明 |
| --- | --- |
| `method` | HTTP 方法，如 `GET`、`POST` |
| `path` | 精确路径，必须以 `/api/ext/` 开头，不支持路径参数 |
| `handler` | 接收 `aiohttp.web.Request` 的异步处理函数 |
| `auth` | 默认 `True`，复用 Web 面板登录认证 |

路由应在插件导入期间注册，以便框架记录插件所有者并在卸载时自动清理。仅对确实需要公开访问的回调使用 `auth=False`，并自行实现签名校验、防重放和限流。

---

## 8. Image Hosting 模块

插件通过 `Application.module_manager` 获取 Image Hosting 模块：

~~~python
from core.application import get_app

app = get_app()
hosting = app.module_manager.get('image_hosting') if app else None

if hosting is not None:
    url = await hosting.upload_any(image_bytes, 'report.png')
else:
    url = None  # 模块未启用或加载失败
~~~

模块加载后，可用 `status()` 检查各图床是否可用。

~~~python
status = hosting.status()
if status.get('cos'):
    result = await hosting.upload_cos_url(
        image_bytes,
        'report.png',
        user_id=event.user_id,
    )
else:
    result = await hosting.upload_any(image_bytes, 'report.png')
~~~

`upload_any()` 按优先级尝试可用图床，有 `upload_url()` 时优先使用，否则用 `upload()`。返回首个以 `http` 开头的字符串，全部失败时返回 `None`。指定图床上传时，按对应 API 处理 URL、结果字典或 `(False, reason)`。

配置、图床列表、动态方法和扩展规范见 [Image Hosting 模块接入文档](image-hosting.md)。模块实例由框架管理生命周期。

---

## 9. 调试与运行限制

### 日志与异常

通过插件上下文记录日志：

~~~python
ctx.log.info('任务开始')

try:
    await risky_operation()
except Exception:
    ctx.log.exception('任务执行失败')
    await event.reply('操作失败，请稍后重试')
~~~

需要写入框架错误中心时：

~~~python
from core.base.logger import PLUGIN, report_error

try:
    await risky_operation()
except Exception as error:
    report_error(PLUGIN, '我的插件', error)
~~~

处理器总执行时间上限为 300 秒。网络请求、渲染和外部命令应设置更短的业务超时。

同步 handler 在线程池中运行。需要 `await` 时用 `async def` 定义 handler，并用 `asyncio.to_thread()` 或 executor 执行同步 I/O，避免阻塞事件循环。后台任务和客户端的清理见[生命周期钩子](#33-生命周期钩子)。

---

## 敏感消息

在全局 `settings.yaml` 登记操作标识和保留的消息前缀。下面的示例使用合成命令。

```yaml
message:
  sensitive_inputs:
    example.seal: "/example-seal"
```

框架使用去除 QQ @ 标签及首尾空白后的正文做区分大小写的前缀匹配。前缀本身和缺少分隔符的输入也会受到保护。前缀重叠时使用最长匹配。此规则适用于私聊、原生群 @ 和全量群消息，模块卸载或业务会话失效后仍然生效。操作标识可使用字母、数字、点、下划线和连字符，最多 64 个字符，以字母或数字开头。

模块在 `setup(ctx)` 中用 `register_sensitive_input_handler` 绑定一个异步处理器。同一操作只能绑定一个处理器，模块卸载时会自动解绑。处理器是可以读取原文的受信任入口，应先校验操作者身份、权限、会话及输入格式，再继续业务操作。处理完成返回 `True`，拒绝或未完成返回 `False`，异常由框架记录为失败。框架在调用处理器前仍执行普通分发路径的黑名单、维护模式和全量群非 @ 权限判断；被拒绝的输入同样记录脱敏审计，处理器不会运行。日志和面板只收到标记与审计字段。通用插件、模块事件钩子和恢复订阅收不到该原始事件。

```python
async def setup(ctx):
    async def handle_input(event, sender):
        if not await can_process(event.raw_user_id, event.group_id):
            return False
        return await process_input(event.content)

    ctx.register_sensitive_input_handler("example.seal", handle_input)
```

发送单条敏感文本或 Markdown 时可向 `sender.reply`、`send_to_group`、`send_to_user` 或 `send_to_channel` 传入 `sensitive=True`。主动发送可传 `sensitive_actor_id` 记录发起者。专用处理器通过这些接口发出的消息自动受保护。

```python
ok, response, payload = await sender.send_to_group(
    group_id, "SYNTHETIC_EXAMPLE_216", sensitive=True,
    sensitive_actor_id=operator_id, send_check=still_allowed,
)
```

这些接口沿用原有返回结构和 `send_check`。载荷和返回值只供调用方在业务流程中使用。敏感回复仍经过 `before_send`。钩子收到 `sensitive=True`、端点、Bot 标识、脱敏的正文和载荷，以及包含身份和路由元信息的事件。返回 `None` 可取消发送，对文案或载荷的修改不参与投递。调用方可用 `send_check` 在 HTTP 请求前复核权限。敏感回复不向 `after_send` 或 `send_failed` 传递载荷。处理器内请勿自行记录或转发原文，或将其交给低层网络、媒体和流式接口。

数据库、实时消息和历史预览显示 `[敏感消息]`。框架使用已知消息与引用 ID 保护带有正文快照的 QQ 引用。引用保护依赖平台提供的标识或快照包含已登记前缀。仅引用敏感消息的普通回复只脱敏引用快照，其自身正文仍按常规路径分发。框架在接收前加载已持久化的标识，新标识即时在内存生效并随日志后台刷写。发送中的敏感消息在确认前按正文保护可信 Bot 回显（仅限对应会话）与引用，普通用户的同文消息不受影响；成功发送后，机器人消息自身已登记的消息/引用 ID 仍整体脱敏，不会退回仅改引用快照。群内消息及 QQ 客户端的留存由平台管理。

## 10. 参考实现

| 路径 | 内容 |
| --- | --- |
| [plugins/alone/示例插件.py](../plugins/alone/示例插件.py) | 媒体、卡片、按钮、交互、用户和群资料、入群审批、禁言、引用、主动消息和 Web 扩展示例 |
| [plugins/system/main.py](../plugins/system/main.py) | 内置系统插件的组织方式和管理命令 |
| [docs/image-hosting.md](image-hosting.md) | 统一图床完整 API 与配置 |

插件可以在 Web 面板的“插件”页面启用、禁用或重载；禁用状态保存在 `data/plugins_disabled.json`。


## 9. 模块群生命周期订阅

模块可通过 `ModuleContext.subscribe_group_lifecycle()` 观察成员加入/退出及 Bot 加入/移出群，
独立于插件匹配和过滤，并获取可关联的处理结果。原有插件 `event_types` 保持现有行为。
通知中的 `union_group_openid` 和退群成员的 `user_openid` 来自平台原始载荷，缺失时为 `None`。
接口版本、原生身份、前置调度顺序、取消/卸载与完成语义见
[模块群生命周期订阅](module-group-lifecycle.md)。


## 10. 模块连接与会话状态

模块可通过 `subscribe_connection_status()` 订阅连接事实，并通过 `get_connection_status()`、
`get_connection_capabilities()` 查询不可变状态与传输能力。API 版本为 `connection_status_api_version == 1`。
官方 WS 的 RESUMED 只说明服务端本轮补发结束，本地模块完成保证需要另行关联处理回执。
Bot/连接/会话代际、事件上下文、Webhook 与自定义网关限制、订阅顺序和错误语义见
[模块连接与会话状态](module-connection-status.md)。
