# Ohana 文档

当前主线是 ChatCore、本地 CLI 和 Tauri 桌面工作区。从 [项目首页](../README.md) 可以启动离线聊天或桌面应用。

## 当前主线

| 文档 | 内容 |
| --- | --- |
| [整体架构](architecture.md) | CLI 和桌面请求如何经过 ChatCore，数据和能力如何分层 |
| [聊天内核与应用](chat-core.md) | 内核接口、子会话、CLI、桌面 QQ 扫码、飞书本人授权及独立办公原型 |
| [外部 App 准入协议](app-admission-protocol.md) | 接入协议草案、账号隔离和跨来源的上下文授权 |
| [运行与验收](implementation-plan.md) | 启动、调试、测试和手工验收 |
| [隐私与数据边界](privacy-spec.md) | 本地存储、模型请求、调试记录与历史资料的使用范围 |

## 独立原型与历史实现

| 文档 | 内容 |
| --- | --- |
| [飞书办公助手原型](chat-core.md#飞书办公助手原型) | 独立 CLI 的群聊日结、待办和逐群发送。桌面集成暂缓 |
| [旧 QQ 发言引擎](engine-spec.md) | OneBot 接入、消息入库、发言判定、上下文和发送 |
| [旧 QQ 引擎部署与验收](implementation-plan.md#旧-qq-引擎) | 旧版配置、部署、验收和故障处理 |
| [记忆与成长规范](memory-spec.md) | 旧引擎使用的人格基线、人物画像、日常记录及更新机制 |
| [资料处理与人格初始化](data-pipeline.md) | 本地历史聊天与博客的归一化、脱敏、统计和抽样 |
| [隐私词表格式](lexicon-privacy.txt) | 词表格式和占位示例 |

旧引擎的人格基线来自对历史材料中表达习惯、兴趣与交流方式的提炼。Ohana 是独立身份，原作者经历属于历史参考资料。运行数据、真实群名单和身份映射在本地维护。

## 代码入口速查

| 项目 | 位置 |
| --- | --- |
| 内核与 SQLite 存储 | [`bot/core/`](../bot/core/) |
| 本地 CLI 与聊天处理器 | [`bot/apps/chat.py`](../bot/apps/chat.py) |
| 桌面 Python 桥接 | [`bot/apps/desktop.py`](../bot/apps/desktop.py) |
| Tauri 宿主与界面 | [`desktop/src-tauri/`](../desktop/src-tauri/) · [`desktop/ui/`](../desktop/ui/) |
| QQ 扫码与本机 NapCat 运行 | [`bot/apps/napcat.py`](../bot/apps/napcat.py) |
| 飞书用户授权与独立原型 | [`bot/apps/feishu/`](../bot/apps/feishu/) |
| 旧 QQ 引擎、人设与工具 | [`bot/engine/`](../bot/engine/) · [`bot/memory/`](../bot/memory/) · [`bot/tools/`](../bot/tools/) |
| 测试 | [`tests/`](../tests/) |
