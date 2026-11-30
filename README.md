# Ohana

Ohana 是一个本地聊天工作区。CLI 和 Tauri 桌面版共享 Python 聊天内核 ChatCore，支持一对一多轮聊天和会话恢复。开发者可以在内核上注册处理器，并行执行或嵌套调用子会话。

## 快速开始

从仓库根目录运行。需要 Python 3.11 或以上，离线回显可直接用于检查收发和会话存储。

```powershell
python -m bot.apps.chat --echo --debug
```

桌面版提供主对话、QQ 和飞书的独立配置页，以及执行与设置变更的活动记录。安装 Rust、MSVC 和 WebView2 后可以启动 Windows 原生窗口。 [桌面版运行与浏览器预览](docs/chat-core.md#桌面工作区)

```powershell
cargo run --locked --manifest-path desktop/src-tauri/Cargo.toml
```

CLI 和桌面开发模式默认使用 `runtime/local-chat.sqlite3`。连接模型时，配置 `OHANA_MODEL_URL`、`OHANA_MODEL` 和服务要求的 `OHANA_MODEL_API_KEY`。准备本机 NapCat 便携包后，可直接在 Ohana 内扫码登录 QQ。飞书使用本人账号授权。勾选会话后，文字和图片保存到对应账号库。 [模型与会话配置](docs/chat-core.md#启动本地聊天终端) · [QQ 和飞书消息收录](docs/chat-core.md#qq-和飞书消息收录)

## 项目结构

```text
Ohana/
├── bot/
│   ├── core/                 # ChatCore、会话与消息类型、SQLite 后端
│   ├── apps/
│   │   ├── chat.py           # CLI 与通用聊天处理器
│   │   ├── desktop.py        # 桌面桥接与本机浏览器预览
│   │   ├── napcat.py         # 本机 NapCat 启停、二维码和连接配置
│   │   └── feishu/           # 桌面用户授权与独立办公原型
│   ├── engine/               # 旧 QQ 群聊引擎与运行记忆
│   ├── memory/               # 旧引擎使用的人格、风格与兴趣基线
│   └── tools/                # 旧引擎的网页和调研工具
├── desktop/
│   ├── src-tauri/            # Rust 宿主、窗口与应用配置
│   └── ui/                   # 桌面与浏览器预览共用界面
├── config/                   # 旧引擎与离线资料处理的配置模板
├── scripts/                  # 历史资料预处理与抽样
├── tests/                    # 聊天内核、应用与旧引擎的测试
└── docs/                     # 架构、运行、验收与参考文档
```

## 文档与验证

- 了解模块边界、会话如何保存，以及历史实现的运行背景。 [文档索引](docs/README.md) · [整体架构](docs/architecture.md)
- 验证 ChatCore、本地 CLI 和桌面应用，或单独运行旧 QQ 引擎。 [运行与验收](docs/implementation-plan.md)
- 处理本地 QQ 导出和历史博客。 [资料处理与人格初始化](docs/data-pipeline.md)

仓库默认忽略原始资料、本地配置、运行数据库、Tauri 编译产物和临时截图。 [数据边界](docs/privacy-spec.md)
