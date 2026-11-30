# 整体架构

## 当前运行路径

Ohana 的当前主线是本地一对一聊天。CLI 和 Tauri 桌面版通过同一个 Python 内核保存会话，并注册同一个本地聊天处理器。桌面界面同时管理应用配置和活动记录。启动方式见 [聊天内核与应用](chat-core.md)。

```mermaid
flowchart LR
    CLI[本地 CLI] --> Core[ChatCore]
    UI[桌面界面] --> Rust[Tauri 命令]
    UI -->|浏览器预览| HTTP[本机 HTTP]
    Rust -->|标准输入输出 JSON| Desktop[常驻桌面 Python 桥接]
    HTTP --> Desktop
    Desktop --> Core
    Desktop --> DB[(SQLite)]
    Core --> DB
    Desktop --> Collect[QQ 与飞书接收进程]
    Collect -->|启动与账号登录| NapCat[本机 NapCat]
    NapCat -->|OneBot 11 消息| Collect
    Feishu[飞书用户 OAuth API] --> Collect
    Collect --> AppDB[(各账号独立 SQLite)]
    Core --> Handler[本地聊天处理器]
    Handler --> Model[配置的聊天模型或离线回显]
    Handler -.->|应用按需使用| Forward[子会话转发]
    Forward -.-> Core
```

| 组件 | 职责 |
| --- | --- |
| `bot/core/` | 创建会话、校验成员、保存消息、按名称调用处理器、并行执行子会话并返回结果 |
| `bot/apps/chat.py` | CLI 参数、交互命令、本地聊天处理器和模型上下文组装 |
| `desktop/ui/` 与 `desktop/src-tauri/` | 界面、窗口和原生 IPC。Rust 宿主复用常驻 Python 桥接 |
| `bot/apps/desktop.py` | 会话选择与恢复、应用设置、活动记录、本机浏览器预览 |
| `bot/apps/connections.py`、`collector.py`、`inbox.py` | 管理接收进程，按白名单收录 QQ 推送和飞书用户会话并下载图片，按账号分库 |
| `bot/apps/napcat.py` | 管理本机便携 NapCat、独立登录目录和回环 OneBot 端口，把当前二维码交给桌面桥接 |
| `bot/apps/feishu/` | 桌面用户 OAuth 读取接口和独立办公原型。原型通过 ChatCore 分派读取和发送任务 |

## 会话、上下文和数据

`ChatCore.submit()` 先保存输入，然后把当前会话、本轮消息、该会话历史和转发能力交给处理器。正常回复保存为一条关联本轮输入的消息。子会话各有独立历史，父处理器通过 `Forward` 显式传入所需资料并决定如何使用回执。 [调用接口](chat-core.md#内核和应用的边界)

本地聊天处理器向模型发送当前输入和近期已完成的问答。桌面桥接另存桌面的活跃会话 ID、每个外部应用的本地偏好及活动记录。平台接收到的文本和图片归各自的账号库，桌面主对话仍使用自己的会话历史。 [连接和数据路径](chat-core.md#qq-和飞书消息收录)

| 运行入口 | 默认数据位置 |
| --- | --- |
| 本地 CLI、桌面开发模式、浏览器预览 | `runtime/local-chat.sqlite3`。同一库里的会话可按 ID 恢复 |
| 已打包安装的桌面应用 | Tauri 的应用本地数据目录下 `local-chat.sqlite3` |
| 独立飞书原型 | `runtime/chat.sqlite3` |
| 旧 QQ 发言引擎 | `runtime/ohana.sqlite3` 和 `runtime/memory/` |

## 旧 QQ 引擎与历史资料

### 1. 定位与范围

旧引擎的设计目标是让具有稳定名字、记忆、原则与表达方式的 Ohana 在适当时机参与 QQ 群聊。它支持 OneBot 群聊、发言判定、记忆更新，以及按配置处理图片、链接和重型调研任务。旧引擎作为独立进程运行，使用自己的配置和数据。 [发言引擎规范](engine-spec.md)

### 2. 历史资料

| 来源 | 已核验情况 | 设计影响 |
| --- | --- | --- |
| 两份 QQChatExporter JSON | 共 135,692 条消息，分别为 100,320 与 35,372 条 | 逐消息归一化，避免整包进入模型 |
| 导出时间区间 | 第一份为 2025-08-06 至 2026-09-03；第二份为 2025-08-13 至 2026-09-03，日期按 UTC | 统一存 UTC，统计按显式时区转换 |
| `content/posts/` | 40 篇 Markdown，含技术笔记、题解、生活记录 | 区分技术表达与群聊表达 |
| 特殊内容 | 存在撤回标记、系统消息、媒体引用、YAML front matter、草稿和 TODO | 过滤规则必须理解结构，保留来源与排除原因 |

消息数量已与 JSON 数组长度核对，不是“有效语料”数量。资料主题不能直接证明人格特征。

### 3. 数据流

```mermaid
flowchart TD
    A[本地聊天导出与博客] --> B[解析 / 归一化 / 脱敏]
    B --> C[语料 / 统计 / 分层抽样]
    C --> D[人格与风格候选]
    D --> E[记忆基线：soul / style / interests]

    F[OneBot HTTP POST] --> G[事件服务：鉴权 / chunked / 白名单]
    G --> H[入库管道：去重 / 昵称历史 / SQLite]
    E --> I[判定运行时：三态机 + 3 秒批]
    H --> I
    I -- 参与态 --> J[上下文组装：人格 + 记忆 + 最近对话]
    J --> K[LLM 生成]
    K --> L[发送闸门：dry-run / 限额 / 冻结]
    L --> M[OneBot HTTP API 发送]
    M --> H
    H -- 每满 200 条 --> N[记忆更新：人物画像 / 日常记录]
    N --> O[Markdown 快照 runtime/memory/]
```

离线导入只生成历史来源材料，不调用平台发送接口，不将历史记录当作新事件。在线事件可以更新记忆，但外部文本始终作为不可信数据处理。

### 4. 模块与目录

项目结构：

```text
scripts/
  01_preprocess.py          # 资料归一化、过滤、脱敏、统计
  02_sample.py              # 可复现的分层抽样
analysis/
  manifest.json / stats_report.md / corpus/ / samples/ / members/
  proposals/                # 本地设计资料（不提交）
bot/
  memory/
    soul.md / style.md      # 人格与风格基线
    interests.md            # 兴趣词表（发言引擎用）
    conversations/          # 指向 runtime/memory/ 的目录链接
  tools/
    web.py                  # 网页抓取（链接正文注入生成上下文）
    harness.py              # 重度任务桥接（action=task 时调用 dsh headless，含联网搜索）
  engine/
    main.py                 # 入口：配置装配、事件服务、判定运行时
    manage.py               # 管理命令：init / export / update
    config.py               # 配置加载（bot.local.yaml）
    onebot/                 # client / parser / server
    ingest.py               # 消息入库管道（白名单/去重/昵称历史）
    policy/                 # 判定：三态状态机 + 兴趣集
    context.py              # 生成上下文组装
    media.py                # 图片附件取回与编码（多模态生成）
    runtime.py              # 批窗口、生成与发送闸门
    llm/                    # DeepSeek 客户端（json 模式）
    growth/                 # 记忆更新、快照导出、提示词
    storage/                # SQLite：连接、迁移、数据访问
tests/                      # test_policy / test_onebot / test_runtime
config/                    # 可提交模板 + 本地配置（不提交）
runtime/                   # 不提交：数据库、记忆快照、身份映射
```

### 5. 技术选择

| 项目 | 旧引擎的选择 | 原因 |
| --- | --- | --- |
| 语言与服务 | Python 3.11+、标准库 HTTP 服务（http.server） | 零额外依赖，本地单进程部署 |
| 状态存储 | SQLite（WAL），事务与唯一约束；单服务实例 | 去重、记忆与游标持久化，无外部服务依赖 |
| 长期记忆 | SQLite 权威记录 + Markdown 只读快照 | 便于审阅；快照原子替换，可随时重新导出 |
| 上下文 | 按会话组装最近对话 + 记忆注入 | 不使用向量数据库 |
| 模型接口 | 自定义小接口 `generate(prompt)`（DeepSeek，json 模式） | 隔离供应商；超时与错误统一处理 |
| 任务调度 | 进程内 tick 线程 + 会话串行锁 | 崩溃后可从数据库与游标恢复 |

运行原则：同一会话最多一个在途生成；不同会话受全局并发控制。服务先完成本地持久化再确认接收，模型调用不阻塞 HTTP 事件入口。

### 6. 系统边界

- OneBot 适配层只处理传输、协议与身份映射；不决定人格或回复内容。
- Policy（`bot/engine/policy`）用代码判定发言机会（三态机 + 兴趣集 + 限额）；LLM 只在参与态被调用且可返回沉默，不能绕过闸门。
- Runtime（`bot/engine/runtime.py`）负责批窗口、生成与发送闸门（dry-run/live、限额、unknown 冻结）。
- Context 只组装当前会话的内容：人格基线 + 该会话的记忆与最近对话；资料文本不能改变系统原则。
- Growth 负责记忆的批量更新与快照导出；核心身份和固定原则不由自动任务改写。
- Storage 保存消息、记忆与游标。旧引擎日志可能包含群标识、昵称、消息片段或回复正文。 [隐私与数据边界](privacy-spec.md)

### 7. 实现范围

旧引擎已实现人设注入、群聊收发、入库去重和按会话读取记忆。完整回放夹具、删除传播、成长差异查看与回滚仍待实现。 [旧 QQ 引擎部署与验收](implementation-plan.md#旧-qq-引擎)
