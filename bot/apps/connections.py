"""Desktop lifetime and status of the incoming-message collectors."""

import json
import re
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from bot.core import DispatchError

from .inbox import archive_path, archive_stats
from .napcat import napcat_directory

APP_NAMES = {"qq": "QQ", "feishu": "飞书"}
NAPCAT_ACCOUNT_KEY = "napcat:qq_account"
NAPCAT_PAUSED_KEY = "napcat:qq_paused"
_EMPTY_STATUS = {"state": "disconnected", "account": None, "detail": ""}


def scope_key(app: str, account: str | None) -> str:
    return f"app:{app}:{account}" if account else f"app:{app}"


def bind_account(workspace: Path, app: str, account: str, *, managed_qq: bool = False) -> None:
    with closing(sqlite3.connect(workspace)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        last_key = f"last_account:{app}"
        if db.execute("SELECT 1 FROM desktop_settings WHERE key = ?", (last_key,)).fetchone() is None:
            # A saved scope from before the first connection belongs to the first verified account.
            db.execute("""
                INSERT OR IGNORE INTO desktop_settings (key, value)
                SELECT ?, value FROM desktop_settings WHERE key = ?
            """, (scope_key(app, account), scope_key(app, None)))
            if app == "feishu":
                key = scope_key(app, account)
                row = db.execute("SELECT value FROM desktop_settings WHERE key = ?", (key,)).fetchone()
                if row:
                    scope = json.loads(row[0])
                    now = int(time.time() * 1000)
                    scope["group_enabled_at"] = dict.fromkeys(scope["groups"], now)
                    scope["private_enabled_at"] = dict.fromkeys(scope.get("private_chats", ()), now)
                    db.execute("UPDATE desktop_settings SET value = ? WHERE key = ?", (json.dumps(scope), key))
        db.execute("INSERT OR REPLACE INTO desktop_settings (key, value) VALUES (?, ?)", (last_key, json.dumps(account)))
        if managed_qq:
            db.executemany("INSERT OR REPLACE INTO desktop_settings (key, value) VALUES (?, ?)",
                           [(NAPCAT_ACCOUNT_KEY, json.dumps(account)), (NAPCAT_PAUSED_KEY, "false")])


def connection_credentials(app: str, identifier, secret) -> tuple[str, str]:
    if not isinstance(identifier, str) or not isinstance(secret, str) or len(secret) > 4096:
        raise DispatchError("连接信息格式有误")
    if any(ord(char) < 32 or ord(char) == 127 for char in secret):
        raise DispatchError("连接凭证包含无效字符")
    identifier, secret = identifier.strip(), secret.strip()
    if app == "qq":
        try:
            address = urlsplit(identifier)
            host = address.hostname
            secure = address.scheme == "wss" or address.scheme == "ws" and host in ("127.0.0.1", "::1", "localhost")
            valid = (secure and host and address.username is None and address.password is None
                     and not address.query and not address.fragment and address.port != 0
                     and len(identifier) <= 512 and not any(char.isspace() for char in identifier))
        except ValueError:
            valid = False
        if not valid:
            raise DispatchError("请输入本机 ws:// 或远程 wss:// OneBot 地址，Token 请单独填写")
    elif not re.fullmatch(r"cli_[0-9a-zA-Z_-]{1,120}", identifier) or not secret:
        raise DispatchError("请输入飞书 OAuth 应用的 App ID 和 App Secret，再用个人账号授权")
    return identifier, secret


@dataclass
class _Connection:
    process: subprocess.Popen | None = None
    status: dict = field(default_factory=lambda: _EMPTY_STATUS.copy())


class Connections:
    def __init__(self, database: Path) -> None:
        self.database = database.resolve()
        self._lock = threading.Lock()
        self._connections = {app: _Connection() for app in APP_NAMES}

    def start(self, app: str, identifier: str, secret: str) -> None:
        self._start(app, {"identifier": identifier, "secret": secret}, pause_restore=app == "qq")

    def start_napcat(self, account: str | None = None, *, restore: bool = False, force_scan: bool = False) -> None:
        try:
            directory = napcat_directory(self.database, verify_version=True)
            self._start("qq", {"napcat_directory": str(directory), "quick_account": None if force_scan else account},
                        restore=restore, pause_restore=force_scan)
        except (DispatchError, OSError) as exc:
            if not restore:
                raise
            with self._lock:
                status = self._connections["qq"].status
                if status["state"] == "disconnected" and not self._napcat_paused():
                    detail = str(exc) if isinstance(exc, DispatchError) else "无法启动 QQ 消息接收服务"
                    status.update(state="error", detail=detail)

    def napcat_available(self) -> bool:
        try:
            napcat_directory(self.database)
        except DispatchError:
            return False
        return True

    def _napcat_paused(self) -> bool:
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute("SELECT value FROM desktop_settings WHERE key = ?", (NAPCAT_PAUSED_KEY,)).fetchone()
        return bool(row and json.loads(row[0]))

    def _pause_napcat(self) -> None:
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT OR REPLACE INTO desktop_settings (key, value) VALUES (?, 'true')", (NAPCAT_PAUSED_KEY,))

    def _start(self, app: str, config: dict, *, restore: bool = False, pause_restore: bool = False) -> None:
        payload = json.dumps(config).encode("utf-8") + b"\n"
        with self._lock:
            if restore and (self._connections[app].status["state"] != "disconnected" or self._napcat_paused()):
                return
            self._stop(app)
            if pause_restore:
                self._pause_napcat()
            process = subprocess.Popen(
                [sys.executable, "-B", "-m", "bot.apps.collector", "--db", str(self.database), app],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            connection = _Connection(process, {**_EMPTY_STATUS, "state": "connecting"})
            self._connections[app] = connection
            try:
                process.stdin.write(payload)
                process.stdin.flush()
            except OSError as exc:
                self._stop(app)
                raise DispatchError("无法启动消息接收服务") from exc
            threading.Thread(target=self._read_status, args=(connection, process.stdout), daemon=True).start()

    def _read_status(self, connection: _Connection, output) -> None:
        with output:
            for raw in output:
                try:
                    status = json.loads(raw)
                    if not isinstance(status, dict) or status.get("state") not in ("authorizing", "connected", "error", "reconnecting"):
                        continue
                except ValueError:
                    continue
                with self._lock:
                    if connection.process is not None:
                        connection.status = status
        with self._lock:
            if connection.process is not None and connection.status["state"] != "error":
                connection.status.update(state="error", detail="消息接收服务已退出")
                connection.status.pop("authorization_url", None)
                connection.status.pop("qr_png", None)

    def _stop(self, app: str) -> None:
        connection = self._connections[app]
        process, connection.process = connection.process, None
        if process is not None:
            try:
                process.stdin.close()  # EOF stops the collector, including blocked platform reads.
            except OSError:
                pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        connection.status.update(state="disconnected", detail="")
        connection.status.pop("authorization_url", None)
        connection.status.pop("qr_png", None)
        connection.status.pop("conversations", None)

    def stop(self, app: str, *, pause_restore: bool = False) -> None:
        with self._lock:
            self._stop(app)
            if pause_restore:
                self._pause_napcat()

    def account(self, app: str) -> str | None:
        with self._lock:
            return self._connections[app].status["account"]

    def close(self) -> None:
        for app in APP_NAMES:
            self.stop(app)

    def statuses(self) -> dict:
        with self._lock:
            statuses = {app: connection.status.copy() for app, connection in self._connections.items()}
        for app, status in statuses.items():
            if status["account"]:
                try:
                    status.update(archive_stats(archive_path(self.database, app, status["account"])))
                except (OSError, sqlite3.Error):
                    status["stats_error"] = True
        return statuses
