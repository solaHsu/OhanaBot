# 聊天内核与应用

## 内核和应用的边界

`bot.core` 使用 Python 标准库。`ConversationStore` 定义存储接口，仓库提供 `SQLiteStore`，支持数据库文件和 `:memory:`。

| 接口 | 用法 |
| --- | --- |
| `open(participants)` | 创建会话并指定参与者 |
| `register(name, handler)` | 注册接收 `Turn` 的异步处理器，由处理器返回回复字符串 |
| `post(conversation_id, actor, text)` | 校验成员后保存一条普通消息 |
| `history(conversation_id, actor)` | 校验成员后按入库顺序读取该会话的消息 |
| `submit(conversation_id, actor, target, text)` | 校验成员并解析目标，保存输入，等待处理器执行，再保存并返回回复 |

`Turn` 包含会话、本轮输入、包含本轮输入的历史，以及 `forward()`。处理器报错时，本轮输入仍留在会话里。回复通过 `in_reply_to` 关联相应输入。

处理器可调用 `await turn.forward(Forward("web.search", query), Forward("db.lookup", query))`。示例名称需要由相应应用注册后才可使用。每路调用各建一个子会话，保存 `parent_id` 和 `parent_message_id`。子处理器只收到该路显式传入的内容。`forward()` 等待一批请求结束，按请求顺序返回 `DispatchResult`，每个结果包含回复或错误。子处理器可以继续转发，默认允许从根会话再向下四层。父处理器负责如何合并回执。 [嵌套与并行示例测试](../tests/test_chat_core.py)

进程内应用通过接口隔离，注册的处理器是可信 Python 代码。接入层负责给调用者验明身份，内核根据传入的身份检查会话成员关系。应用自行管理平台凭证和业务权限。本地 CLI 和桌面复用的聊天处理器目前负责模型问答或离线回显，委派逻辑由相应应用的处理器显式调用。 [整体运行路径](architecture.md)

## 启动本地聊天终端

使用 Python 3.11 或以上，从仓库根目录启动。离线回显模式可以检查 CLI、ChatCore 和 SQLite 是否连通。

```powershell
python -m bot.apps.chat --echo --debug
```

连接模型时，在启动终端的环境里配置下列变量，再运行 `python -m bot.apps.chat`。桌面应用沿用这些变量。

| 环境变量 | 用途 |
| --- | --- |
| `OHANA_MODEL_URL` | 兼容 Chat Completions 的完整请求地址 |
| `OHANA_MODEL` | 模型服务要求的模型名 |
| `OHANA_MODEL_API_KEY` | 模型服务要求鉴权时使用的 API Key |

- 启动时会显示会话 ID。退出后可用 `--conversation <ID>` 恢复，交互中可用 `/history` 查看记录、`/help` 查看命令、`/exit` 退出。
- 会话默认存入 `runtime/local-chat.sqlite3`。用 `--db <路径>` 选择调试库，或用 `--db :memory:` 跑临时测试。
- `--debug` 将消息 ID、上下文条数和回复耗时写入标准错误。`--context-messages N` 设置发给模型的消息上限，默认 40 条。上下文由当前输入和能完整容纳的近期问答组成。失败的输入仍可用 `/history` 查看。
- `--once "你好"` 处理一条消息后退出。回复写入标准输出，会话 ID 写入标准错误，可搭配 `--echo`、`--debug` 和 `--conversation` 用于脚本和回归验证。
- Windows 下 CLI 的输入和输出使用 UTF-8。

## 桌面工作区

桌面版使用 Tauri 2。安装 Python 3.11+ 与 Windows 的 Rust、MSVC 和 WebView2 依赖，从仓库根目录启动。 [Tauri 平台先决条件](https://v2.tauri.app/start/prerequisites/)

```powershell
cargo run --locked --manifest-path desktop/src-tauri/Cargo.toml
```

桌面的「新对话」创建会话，「会话」可查看或恢复完整的会话 ID。开发模式使用 `runtime/local-chat.sqlite3`，与 CLI 共用数据库时可以按 ID 互相恢复。打包安装的应用默认使用应用本地数据目录。可设置 `OHANA_DESKTOP_DB` 的绝对路径以使用独立调试库。Python 默认从 `PATH` 查找，也可以设置 `OHANA_PYTHON` 指定解释器。缺少模型地址或模型名时，桌面进入离线回显。

活动记录显示最近 100 条执行结果、回复错误和配置变更，支持「对话」和「应用配置」筛选。

没有 Rust 工具链时，可使用同一套界面和 ChatCore 在本机浏览器预览。

```powershell
python -m bot.apps.desktop --preview
```

浏览器访问 `http://127.0.0.1:8765`。预览仅监听本机，可用 `--port` 指定端口，用 `--db <路径>` 指定独立调试库。 [手工验收与测试](implementation-plan.md#本地聊天与桌面工作区)

## QQ 和飞书消息收录

用桌面实际使用的 Python 安装 QQ 接入依赖。如果设置了 `OHANA_PYTHON`，请用该路径对应的解释器执行安装。

```powershell
python -m pip install -r desktop/requirements.txt
```

- **QQ 托管登录**。当前支持 NapCat v4.18.42 Windows Node 便携包。开发环境解压到 `runtime/napcat`，让 `node.exe`、`index.js` 和 `wrapper.node` 位于该目录根部，也可通过 `OHANA_NAPCAT_DIR` 指定新解压的本机便携目录。打包版默认从工作区数据库同级的 `napcat` 目录加载便携版。首次点「连接 QQ」后在 Ohana 窗口扫码。连上后，Ohana 会记录账号，下次打开同一工作区时优先用 NapCat 的本地会话快速登录。升级自旧版时，先点一次「连接 QQ」以启用启动时恢复。QQ 要求重新验证时会显示二维码，也可以主动选择「重新扫码 / 切换账号」。点「断开」会停止托管网关并暂停自动恢复，下次点「连接 QQ」仍可尝试快速登录。Ohana 为每次运行分配本机 WebSocket 端口和 Token。便携运行包由使用者单独提供。 [社区归档](https://github.com/XingYunStar/NapCatQQ/releases/tag/v4.18.42) · [NapCat 快速登录实现](https://github.com/XingYunStar/NapCatQQ/blob/v4.18.42/packages/napcat-shell/base.ts#L474-L497)
- **手动连接 OneBot**。在网关登录 QQ，启用 OneBot 11 正向 WebSocket，消息格式选数组。Ohana 的 QQ 页面选择「手动连接 OneBot」，再填实际地址和 Token。远程网关使用 `wss://`。两种登录方式都通过 `get_group_list` 和 `get_friend_list` 读取群聊和可选私聊联系人。 [OneBot 11 标准 API](https://github.com/botuniverse/onebot-11/blob/master/api/public.md)
- **OpenQQ 图片**。Ohana 读取与正向 WebSocket 使用相同回环 IP 和端口的 `/openqq/media/` 地址。默认连接地址为 `ws://127.0.0.1:3001/`。使用 OpenQQ 的独立 HTTP 端口提供图片时，请关闭该 HTTP 服务，让媒体通过正向 WebSocket 的端口提供。 [OpenQQ 连接与媒体说明](https://github.com/feijx3/OpenQQ/blob/main/docs/connect.md)
- **飞书**。在开放平台准备一个允许本人授权的应用，将 `http://127.0.0.1:18764/feishu/callback` 加入应用的重定向 URL。在用户身份下配置 `im:chat:read`、`im:message:readonly`、`im:message.group_msg:get_as_user`、`im:message.p2p_msg:get_as_user`、`im:resource` 和 `offline_access` 后发布。在 Ohana 的飞书页输入该 OAuth 应用的 App ID 和 App Secret，点击「用飞书账号登录」，在飞书官方浏览器页面用自己的账号授权。授权后以本人身份访问权限范围内的会话。 [飞书用户授权](https://open.feishu.cn/document/server-docs/api-call-guide/calling-process/get-access-token?lang=zh-CN) · [官方本机回调示例](https://github.com/larksuite/lark-samples/blob/main/web_app_with_auth/python/README.zh.md) · [读取消息](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/list)
- **收录范围**。连接后可搜索群聊与私聊，逐项勾选会话，再点击「保存配置」。飞书列表受本人的授权范围限制。可通过「手动填写群标识」补充 QQ 群号或飞书群 ID。首次连接采用预先保存的群名单，切换到另一个新账号时重新选择。旧版的全量私聊开关停止生效，需要重新勾选私聊。此前的本地归档仍可保留。页面会显示连接状态、已入库消息数和图片的下载状态。

接收进程随桌面或预览服务运行。QQ 在连接期间接收推送，断线后尝试重连。飞书每轮结束后等待 15 秒再同步，从启用收录的时间起读取并保存进度，撤销收录再开启会建立新的时间窗口。同步间隔还受会话数、飞书接口权限及限流影响。手动 OneBot 和飞书的凭证仅用于本次运行，重启后需要重新连接。

每个平台账号的库位于 `<工作区库文件名>.apps/<平台>/<账号键>/events.sqlite3`。飞书新库以登录用户的 `open_id` 隔离。图片字节与消息在同一个账号库保存，支持 QQ 数组消息中的图片，以及飞书图片消息和富文本中的图片。桌面主对话使用自己的本地历史。

## 飞书办公助手原型

这是可单独从本机终端运行的原型。桌面接入暂缓，原型通过 `--group` 参数指定群聊名单。

使用 Python 3.11 或以上，驱动方式是本机终端。飞书侧以企业自建应用身份读取配置群的历史消息和发送消息。应用需要开通相应的权限，机器人需要加入目标群。 [获取会话历史消息](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/list) · [发送消息](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/create) · [获取应用凭证](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/authentication-management/access-token/tenant_access_token)

在本机环境中配置 `FEISHU_APP_ID` 和 `FEISHU_APP_SECRET`。如需总结和提取待办，再配置 `OHANA_MODEL_URL`（兼容 Chat Completions 的完整 URL）、`OHANA_MODEL`（模型名）以及服务所需的 `OHANA_MODEL_API_KEY`。总结与待办会把本次读取的文本发给所配置的模型，并把输出写入本地会话库。

```powershell
python -m bot.apps.feishu --group "项目=oc_项目群ID" --group "运营=oc_运营群ID"
```

| 输入 | 行为 |
| --- | --- |
| `帮我总结一下今天的消息` | 并行读取配置群按北京时间的当日文本，逐群概括进展、决定、风险和后续行动。 |
| `今天有哪些工作要跟进` | 从相同范围提取待办、承诺、负责人和截止时间。 |
| `群发 项目,运营 \| 明早十点开会` | 逐群发送正文并返回每个群的消息 ID 或发送异常。 |

`--once "今日总结"` 处理一条请求后退出。退出码 `0` 表示助手返回了应答，逐群业务结果以应答为准。交互模式可用 `--conversation <ID>` 继续已有会话，默认会话库在 `runtime/chat.sqlite3`。当前日结覆盖配置群的顶层文本消息，待办按需提取，定时推送和飞书内对话入口尚未接入。
