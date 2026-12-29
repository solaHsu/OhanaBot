"""Local JSON bridge for the desktop workspace."""

import argparse
import asyncio
import json
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from bot.core import ChatCore, DispatchError, SQLiteStore

from .chat import _ACTOR, _TARGET, model_settings, register_local_chat
from .connections import APP_NAMES, NAPCAT_ACCOUNT_KEY, NAPCAT_PAUSED_KEY, Connections, connection_credentials, scope_key
from .napcat import is_qq_account, napcat_profile

_DEFAULT_APPS = {app: {"groups": [], "accept_private": False} for app in APP_NAMES}
_UI = Path(__file__).resolve().parents[2] / "desktop" / "ui"
_MAX_REQUEST = 128_000


class Workspace:
    def __init__(self, core: ChatCore, connection: sqlite3.Connection, connections: Connections | None) -> None:
        self.core = core
        self.connection = connection
        self.connections = connections
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS desktop_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS desktop_activity (
                id INTEGER PRIMARY KEY, time TEXT NOT NULL, category TEXT NOT NULL,
                title TEXT NOT NULL, detail TEXT NOT NULL, status TEXT NOT NULL
            );
        """)
        settings = model_settings()
        self.model = settings[1] if all(settings[:2]) else None
        register_local_chat(core, settings, echo=self.model is None)

    def get(self, key: str, default=None):
        row = self.connection.execute("SELECT value FROM desktop_settings WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def put(self, key: str, value) -> None:
        self.connection.execute(
            "INSERT OR REPLACE INTO desktop_settings (key, value) VALUES (?, ?)", (key, json.dumps(value)),
        )

    def remembered_qq(self) -> str | None:
        account = self.get(NAPCAT_ACCOUNT_KEY)
        if is_qq_account(account):
            return account
        # Earlier versions recorded only the connected account. A managed OneBot profile distinguishes it from an external gateway.
        previous = self.get("last_account:qq")
        if is_qq_account(previous) and (napcat_profile(self.connections.database) / "config" / f"onebot11_{previous}.json").is_file():
            return previous
        return None

    def record(self, category: str, title: str, detail: str, status: str = "success") -> None:
        self.connection.execute(
            "INSERT INTO desktop_activity (time, category, title, detail, status) VALUES (?, ?, ?, ?, ?)",
            (datetime.now(timezone.utc).isoformat(), category, title, detail, status),
        )

    def app_status(self) -> dict:
        states = self.connections.statuses() if self.connections else {}
        for app in APP_NAMES:
            state = states.setdefault(app, {"state": "disconnected"})
            account = state.get("account") or self.get(f"last_account:{app}")
            scope = self.get(scope_key(app, account), _DEFAULT_APPS[app])
            selected = {"groups": scope["groups"], "accept_private": scope["accept_private"]}
            if "private_chats" in scope:
                selected["private_chats"] = scope["private_chats"]
            state.update(identifier=self.get(f"connection:{app}", ""), scope_account=account,
                         scope=selected)
            if app == "qq" and self.connections:
                state["napcat_available"] = self.connections.napcat_available()
        return states

    def snapshot(self, conversation: str | None, notice: str | None = None, reply_failed: bool = False) -> dict:
        states = self.app_status()
        return {
            "apps": {app: state["scope"] for app, state in states.items()},
            "connections": states,
            "conversation": conversation,
            "messages": [asdict(message) for message in self.core.history(conversation, _ACTOR)] if conversation else [],
            "activities": [dict(row) for row in self.connection.execute("SELECT * FROM desktop_activity ORDER BY id DESC LIMIT 100")],
            "model": self.model,
            "notice": notice,
            "reply_failed": reply_failed,
        }

    def request(self, action: str, payload: dict) -> dict:
        if action == "app_status":
            return self.app_status()
        conversation = self.get("conversation")
        notice = None
        reply_failed = False
        if action == "open_chat":
            conversation = self.core.open([_ACTOR]).id
            with self.connection:
                self.put("conversation", conversation)
        elif action == "restore_chat":
            conversation = payload.get("conversation", "")
            if not isinstance(conversation, str) or not conversation.strip():
                raise DispatchError("请输入会话 ID")
            conversation = conversation.strip()
            self.core.history(conversation, _ACTOR)
            with self.connection:
                self.put("conversation", conversation)
        elif action == "save_app":
            self.save_app(payload)
        elif action in ("connect_app", "disconnect_app"):
            app = payload.get("app")
            if not isinstance(app, str) or app not in APP_NAMES:
                raise DispatchError("未知应用")
            if self.connections is None:
                raise DispatchError("请从桌面或浏览器预览连接外部应用")
            mode = payload.get("mode")
            if action == "connect_app" and mode in ("napcat", "napcat_scan"):
                if app != "qq":
                    raise DispatchError("NapCat 仅用于连接 QQ")
                if mode == "napcat_scan":
                    self.connections.start_napcat(force_scan=True)
                else:
                    self.connections.start_napcat(self.remembered_qq())
            elif action == "connect_app":
                identifier, secret = connection_credentials(app, payload.get("identifier"), payload.get("secret", ""))
                with self.connection:
                    self.put(f"connection:{app}", identifier)
                self.connections.start(app, identifier, secret)
            else:
                self.connections.stop(app, pause_restore=app == "qq")
        elif action == "send":
            text = payload.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > 16_000:
                raise DispatchError("消息须为 1 至 16000 个字符")
            if payload.get("conversation") != conversation:
                raise DispatchError("当前会话已切换，请重新打开会话再发送")
            if conversation is None:
                conversation = self.core.open([_ACTOR]).id
                with self.connection:
                    self.put("conversation", conversation)
            try:
                asyncio.run(self.core.submit(conversation, _ACTOR, _TARGET, text))
            except DispatchError as exc:
                reply_failed = True
                notice = str(exc)
            try:
                with self.connection:
                    if reply_failed:
                        self.record("chat", "回复失败", notice, "error")
                    elif self.model is None:
                        self.record("chat", "完成本地回显", "离线调试 · 已写入会话")
                    else:
                        self.record("chat", "生成会话回复", f"{self.model} · 已写入会话")
            except sqlite3.Error:
                notice = f"{notice}。活动记录暂时无法写入。" if reply_failed else "回复已保存，活动记录暂时无法写入。"
        elif action == "load":
            if self.connections is not None and not self.get(NAPCAT_PAUSED_KEY, False):
                account = self.get(NAPCAT_ACCOUNT_KEY)
                if is_qq_account(account):
                    self.connections.start_napcat(account, restore=True)
        else:
            raise DispatchError("未知的桌面操作")
        return self.snapshot(conversation, notice, reply_failed)

    def save_app(self, payload: dict) -> None:
        app = payload.get("app")
        groups = payload.get("groups")
        private = payload.get("accept_private")
        private_chats = payload.get("private_chats")
        if not isinstance(app, str) or app not in APP_NAMES:
            raise DispatchError("未知应用")
        if not isinstance(groups, list) or len(groups) > 100 or (private_chats is None and not isinstance(private, bool)):
            raise DispatchError("应用设置格式有误")
        if private_chats is not None and (not isinstance(private_chats, list) or len(private_chats) > 1000):
            raise DispatchError("最多可选择 1000 个私聊")
        if any(not isinstance(chat, str) or len(chat.strip()) > 120 for chat in groups + (private_chats or [])):
            raise DispatchError("会话标识应为最多 120 字的文本")
        groups = list(dict.fromkeys(group.strip() for group in groups if group.strip()))
        if private_chats is not None:
            private_chats = list(dict.fromkeys(chat.strip() for chat in private_chats if chat.strip()))
            private = bool(private_chats)
        connected = self.connections.account(app) if self.connections else None
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            account = connected or self.get(f"last_account:{app}")
            if payload.get("scope_account") != account:
                raise DispatchError("接入账号已切换，请核对当前账号后重新保存")
            key = scope_key(app, account)
            scope = {"groups": groups, "accept_private": private}
            if private_chats is not None:
                scope["private_chats"] = private_chats
            if app == "feishu":
                previous = self.get(key, {})
                now = int(time.time() * 1000)
                enabled = previous.get("group_enabled_at", {})
                scope["group_enabled_at"] = {group: enabled.get(group, now) for group in groups}
                enabled = previous.get("private_enabled_at")
                enabled = enabled if isinstance(enabled, dict) else {}
                scope["private_enabled_at"] = {chat: enabled.get(chat, now) for chat in private_chats or ()}
            self.put(key, scope)
            private_label = f"{len(private_chats or ())} 个私聊"
            self.record("settings", f"保存 {APP_NAMES[app]} 设置", f"{len(groups)} 个群 · {private_label} · 本地配置")


def dispatch(database: Path, request: dict, connections: Connections | None = None) -> dict:
    try:
        if not isinstance(request, dict) or not isinstance(request.get("payload", {}), dict):
            raise DispatchError("请求格式有误")
        with closing(SQLiteStore(database)) as store, closing(sqlite3.connect(database)) as connection:
            workspace = Workspace(ChatCore(store), connection, connections)
            return {"data": workspace.request(request.get("action"), request.get("payload", {}))}
    except DispatchError as exc:
        return {"error": str(exc)}
    except (sqlite3.Error, OSError, ValueError):
        return {"error": "无法读写本地工作区"}


def _preview(database: Path, port: int) -> None:
    connections = Connections(database)

    class PreviewHandler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=_UI, **kwargs)

        def do_POST(self):
            host = f"127.0.0.1:{self.server.server_port}"
            if self.path != "/api/desktop" or self.headers.get("Host") != host:
                self.send_error(404)
                return
            if self.headers.get("Origin") != f"http://{host}" or self.headers.get_content_type() != "application/json":
                self.send_error(403)
                return
            try:
                size = int(self.headers["Content-Length"])
                if not 0 < size <= _MAX_REQUEST:
                    raise ValueError
                result = dispatch(database, json.loads(self.rfile.read(size)), connections)
            except (TypeError, ValueError):
                self.send_error(400)
                return
            body = json.dumps(result, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with closing(connections), ThreadingHTTPServer(("127.0.0.1", port), PreviewHandler) as server:
        print(f"http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()


def _serve(database: Path) -> None:
    with closing(Connections(database)) as connections:
        for line in sys.stdin.buffer:
            if len(line) > _MAX_REQUEST:
                result = {"error": "桌面操作内容过长"}
            else:
                try:
                    result = dispatch(database, json.loads(line), connections)
                except ValueError:
                    result = {"error": "请求格式有误"}
            sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8") + b"\n")
            sys.stdout.buffer.flush()


def main() -> None:
    parser = argparse.ArgumentParser(description="Ohana desktop bridge")
    parser.add_argument("--db", type=Path, default=Path("runtime/local-chat.sqlite3"))
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if args.preview:
        try:
            _preview(args.db, args.port)
        except KeyboardInterrupt:
            pass
        return
    if args.serve:
        _serve(args.db)
        return
    try:
        request = json.loads(sys.stdin.buffer.read(_MAX_REQUEST + 1))
        result = dispatch(args.db, request)
    except ValueError:
        result = {"error": "请求格式有误"}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    main()
