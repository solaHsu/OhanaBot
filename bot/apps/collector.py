"""Long-lived, read-only adapters for OneBot 11 and Feishu."""

import argparse
import json
import os
import re
import sqlite3
import sys
import threading
import time
from contextlib import closing
from functools import partial
from http.client import HTTPException
from pathlib import Path
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from bot.core import DispatchError

from ._http import ServiceError
from .connections import bind_account, scope_key
from .feishu.user import OPEN_API, FeishuLoginRequired, UserClient, authorize
from .inbox import Inbox, IncomingMessage, archive_path
from .napcat import NapCat, is_qq_account

_MAX_IMAGE = 20 * 1024 * 1024
_QQ_IMAGE_DOMAINS = ("qpic.cn", "multimedia.nt.qq.com.cn", "multimedia.nt.qq.com")
_QQ_LOOPBACK_IPS = ("127.0.0.1", "::1")
_OPENQQ_MEDIA_PATH = re.compile(r"(/openqq/media/[a-f0-9]{64})(?:/[^/]*)?")
_FEISHU_IMAGE_DOMAINS = ("open.feishu.cn",)
_FEISHU_POLL_SECONDS = 15


def _timestamp(value, scale: int = 1) -> int | None:
    try:
        result = int(value) * scale
        return result if 0 <= result < 2**63 else None
    except (TypeError, ValueError, OverflowError):
        return None


def qq_message(event: dict, account: str) -> IncomingMessage | None:
    kind = event.get("message_type")
    if event.get("post_type") != "message" or kind not in ("group", "private"):
        return None
    if str(event.get("self_id")) != account:
        raise ServiceError("QQ 网关报告的账号已变化，请重新连接")
    sender = event.get("user_id")
    channel = event.get("group_id") if kind == "group" else sender
    key = event.get("message_id")
    if None in (sender, channel, key) or str(sender) == account:
        return None
    parts = event.get("message")
    text, images = [], []
    if isinstance(parts, list):
        for part in parts:
            if not isinstance(part, dict) or not isinstance(data := part.get("data"), dict):
                continue
            if part.get("type") == "text" and isinstance(data.get("text"), str):
                text.append(data["text"])
            elif part.get("type") == "image":
                url = data.get("url") or data.get("file")
                images.append(url if isinstance(url, str) else "")
                text.append("[图片]")
            elif part.get("type") == "at" and data.get("qq"):
                text.append(f"@{data['qq']}")
    elif isinstance(parts, str):
        text.append(parts)
    return IncomingMessage(kind, str(channel), str(key), str(sender), _timestamp(event.get("time"), 1000),
                           "".join(text), tuple(images))


def feishu_message(message: dict, kind: str, channel: str) -> IncomingMessage | None:
    message_id = message.get("message_id")
    if (not isinstance(message_id, str) or not message_id or message.get("deleted")
            or message.get("chat_id") != channel):
        return None
    sender = message.get("sender")
    sender_id = sender.get("id") if isinstance(sender, dict) else None
    body = message.get("body")
    try:
        content = json.loads(body.get("content") or "{}") if isinstance(body, dict) else {}
    except (TypeError, ValueError, RecursionError):
        content = {}
    text, images = [], []
    if isinstance(content, dict):
        if message.get("msg_type") == "image":
            images.append(content.get("image_key"))
            text.append("[图片]")
        elif message.get("msg_type") == "post":
            post = content if "content" in content else next(
                (item for item in content.values() if isinstance(item, dict) and "content" in item), {}
            )
            if isinstance(post.get("title"), str) and post["title"]:
                text.append(post["title"] + "\n")
            rows = post.get("content")
            for row in rows if isinstance(rows, list) else ():
                if not isinstance(row, list):
                    continue
                for item in row:
                    if not isinstance(item, dict):
                        continue
                    if item.get("tag") == "img":
                        images.append(item.get("image_key"))
                        text.append("[图片]")
                    elif isinstance(item.get("text"), str):
                        text.append(item["text"])
                text.append("\n")
        elif isinstance(content.get("text"), str):
            text.append(content["text"])
    return IncomingMessage(kind, channel, message_id, str(sender_id or ""), _timestamp(message.get("create_time")),
                           "".join(text).rstrip("\n"), tuple(key if isinstance(key, str) else "" for key in images))


class ImageRejected(ValueError):
    pass


def _image_url(url: str, domains: tuple[str, ...]) -> str:
    address = urlsplit(url)
    host = address.hostname or ""
    if (address.scheme not in ("http", "https") or address.username is not None
            or address.password is not None or address.port not in (None, 80, 443)
            or not any(host == domain or host.endswith("." + domain) for domain in domains)):
        raise ImageRejected("图片地址超出平台范围")
    return url


def download_image(url: str, domains: tuple[str, ...], token: str = "") -> tuple[str, bytes]:
    class PlatformRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if token and not newurl.startswith("https://"):
                raise ImageRejected("飞书图片需要 HTTPS")
            return super().redirect_request(req, fp, code, msg, headers, _image_url(newurl, domains))

    request = Request(_image_url(url, domains))
    if token:
        # A redirect must not receive the app's API token.
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    return _read_image(build_opener(PlatformRedirect()), request)


def _read_image(opener, request: Request) -> tuple[str, bytes]:
    with opener.open(request, timeout=12) as response:
        declared = response.headers.get("Content-Length", "")
        expected = int(declared) if declared.isdecimal() else None
        if expected is not None and expected > _MAX_IMAGE:
            raise ImageRejected("图片超过 20 MiB")
        content = response.read(_MAX_IMAGE + 1)
    if len(content) > _MAX_IMAGE:
        raise ImageRejected("图片超过 20 MiB")
    if expected is not None and len(content) < expected:
        raise HTTPException("图片响应未接收完整")
    for signature, mime in ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
                            (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"), (b"BM", "image/bmp")):
        if content.startswith(signature):
            return mime, content
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return "image/webp", content
    raise ImageRejected("资源没有可识别的图片格式")


class _NoImageRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ImageRejected("本机网关图片地址不能重定向")


def _qq_image(identifier: str, _message_id: str, url: str) -> tuple[str, bytes]:
    gateway, media = urlsplit(identifier), urlsplit(url)
    secure = gateway.scheme == "wss"
    default_port = 443 if secure else 80
    media_port = media.port if media.port is not None else default_port
    if (media.hostname in _QQ_LOOPBACK_IPS and gateway.hostname == media.hostname
            and media.scheme == ("https" if secure else "http")
            and media_port == (gateway.port or default_port)
            and media.username is None and media.password is None and not media.query and not media.fragment
            and (resource := _OPENQQ_MEDIA_PATH.fullmatch(media.path))):
        # The filename is display-only. Request the gateway's canonical resource path.
        request = Request(media._replace(path=resource[1]).geturl())
        return _read_image(build_opener(ProxyHandler({}), _NoImageRedirect()), request)
    return download_image(url, _QQ_IMAGE_DOMAINS)


def _emit(state: str, account: str | None = None, detail: str = "", **fields) -> None:
    message = json.dumps({"state": state, "account": account, "detail": detail, **fields}, ensure_ascii=False)
    sys.stdout.buffer.write(message.encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


class Collector:
    def __init__(self, database, app: str) -> None:
        self.database = database
        self.app = app
        self.account = None
        self.inbox = None
        self.images_ready = threading.Event()

    def connect_account(self, account: str, get_image, *, managed_qq: bool = False) -> None:
        if self.account != account:
            if self.account is not None:
                raise ServiceError("接入账号已变化，请重新连接")
            self.inbox = Inbox(archive_path(self.database, self.app, account))
            bind_account(self.database, self.app, account, managed_qq=managed_qq)
            self.account = account
            threading.Thread(target=self._collect_images, args=(get_image,), daemon=True).start()
        _emit("connected", account)

    def scope(self) -> dict:
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute("SELECT value FROM desktop_settings WHERE key = ?", (scope_key(self.app, self.account),)).fetchone()
        return json.loads(row[0]) if row else {}

    def ingest(self, message: IncomingMessage | None) -> None:
        if message is None or self.inbox is None:
            return
        settings = self.scope()
        if message.channel_type == "group":
            allowed = message.channel_id in settings.get("groups", ())
        else:
            allowed = message.channel_id in settings.get("private_chats", ())
        if self.app == "feishu":
            enabled_at = _feishu_enabled_at(settings, message.channel_type, message.channel_id)
            allowed = allowed and enabled_at is not None and message.occurred_at is not None and message.occurred_at >= enabled_at
        if allowed:
            self.inbox.append(message)
            if message.images:
                self.images_ready.set()

    def _collect_images(self, get_image) -> None:
        while True:
            try:
                job = self.inbox.next_image()
                if job:
                    row, message_id, reference, attempts = job
                    try:
                        mime_type, content = get_image(message_id, reference)
                    except ValueError:
                        self.inbox.image_failed(row, attempts + 1, retry=False)
                    except (OSError, HTTPException, ServiceError):
                        self.inbox.image_failed(row, attempts + 1, retry=True)
                    else:
                        self.inbox.store_image(row, mime_type, content)
                    continue
            except sqlite3.Error:
                pass  # Keep pending jobs available for another attempt.
            self.images_ready.wait(1)
            self.images_ready.clear()


_QQ_CATALOG_ACTIONS = {"group": "get_group_list", "private": "get_friend_list"}


def qq_conversations(kind: str, rows: list) -> list[dict]:
    result = {}
    key, fields = ("group_id", ("group_name",)) if kind == "group" else ("user_id", ("remark", "nickname"))
    for row in rows:
        if not isinstance(row, dict) or not (identifier := str(row.get(key) or "")).isascii() or not identifier.isdigit():
            continue
        name = next((row[field] for field in fields if isinstance(row.get(field), str) and row[field].strip()), identifier)
        result[identifier] = {"id": identifier, "kind": kind, "name": name}
    return list(result.values())


def _run_qq(collector: Collector, identifier: str, secret: str, napcat: NapCat | None = None,
            expected_account: str | None = None) -> None:
    import websocket

    def read(ws) -> dict:
        opcode, raw = ws.recv_data(control_frame=True)
        if opcode == websocket.ABNF.OPCODE_CLOSE:
            raise OSError("closed")
        if opcode not in (websocket.ABNF.OPCODE_TEXT, websocket.ABNF.OPCODE_BINARY):
            return {}
        try:
            frame = json.loads(raw)
        except (ValueError, RecursionError):
            return {}
        return frame if isinstance(frame, dict) else {}

    headers = {"Authorization": f"Bearer {secret}"} if secret else {}
    gateway_host = urlsplit(identifier).hostname
    no_proxy = [gateway_host] if gateway_host in (*_QQ_LOOPBACK_IPS, "localhost") else None
    startup_deadline = time.monotonic() + 15
    while True:
        if napcat is not None:
            napcat.require_running()
            if collector.account is None and time.monotonic() >= startup_deadline:
                raise ServiceError("无法连接本次启动的 NapCat，请重新扫码")
        try:
            ws = websocket.create_connection(identifier, header=headers, timeout=8, redirect_limit=0, http_no_proxy=no_proxy)
            try:
                ws.send(json.dumps({"action": "get_login_info", "echo": "ohana-login"}))
                deadline = time.monotonic() + 8
                pending = []
                while time.monotonic() < deadline:
                    frame = read(ws)
                    if frame.get("echo") == "ohana-login":
                        break
                    if frame.get("post_type") == "message" and len(pending) < 128:
                        pending.append(frame)
                else:
                    raise ServiceError("QQ 网关没有返回登录信息")
                data = frame.get("data")
                account = str(data.get("user_id") or "") if isinstance(data, dict) else ""
                if frame.get("retcode") != 0 or not is_qq_account(account):
                    raise ServiceError("请先在 OneBot 网关登录 QQ")
                if expected_account is not None and account != expected_account:
                    raise ServiceError("快速登录返回了其他 QQ 账号，请重新扫码")
                collector.connect_account(account, partial(_qq_image, identifier), managed_qq=napcat is not None)
                for frame in pending:
                    collector.ingest(qq_message(frame, account))
                ws.settimeout(30)
                next_catalog = 0.0
                catalog = {}
                catalog_errors = set()
                while True:
                    if time.monotonic() >= next_catalog:
                        next_catalog = time.monotonic() + 30
                        for kind, action in _QQ_CATALOG_ACTIONS.items():
                            ws.send(json.dumps({"action": action, "echo": f"ohana-catalog-{kind}"}))
                    try:
                        frame = read(ws)
                    except websocket.WebSocketTimeoutException:
                        ws.ping()
                        ws.settimeout(8)
                        frame = read(ws)
                        ws.settimeout(30)
                    echo = frame.get("echo")
                    kind = echo.removeprefix("ohana-catalog-") if isinstance(echo, str) else ""
                    if isinstance(echo, str) and echo.startswith("ohana-catalog-") and kind in _QQ_CATALOG_ACTIONS:
                        if frame.get("retcode") == 0 and isinstance(frame.get("data"), list):
                            catalog[kind] = qq_conversations(kind, frame["data"])
                            catalog_errors.discard(kind)
                        else:
                            catalog_errors.add(kind)
                        detail = "QQ 网关暂未提供完整的群聊或好友列表" if catalog_errors else ""
                        _emit("connected", account, detail, conversations=[row for rows in catalog.values() for row in rows])
                    else:
                        collector.ingest(qq_message(frame, account))
            finally:
                ws.close(timeout=1)
        except ServiceError as exc:
            _emit("error", collector.account, str(exc))
            return
        except websocket.WebSocketBadStatusException as exc:
            if exc.status_code in (401, 403):
                _emit("error", collector.account, "QQ 网关拒绝连接，请检查 Token")
                return
        except (OSError, websocket.WebSocketException):
            pass
        if napcat is None or collector.account is not None:
            _emit("reconnecting", collector.account, "QQ 网关暂不可用，正在重试")
        time.sleep(3)


def _feishu_enabled_at(scope: dict, kind: str, chat: str) -> int | None:
    enabled = scope.get("private_enabled_at" if kind == "private" else "group_enabled_at")
    return enabled.get(chat) if isinstance(enabled, dict) else None


def _feishu_conversations(entries) -> list[dict]:
    conversations = {}
    for entry in entries:
        chat = entry.get("chat_id")
        if not isinstance(chat, str) or not chat:
            continue
        mode = entry.get("chat_mode")
        if mode not in ("group", "topic", "p2p"):
            continue
        name = entry.get("name")
        conversations[chat] = {"id": chat, "kind": "private" if mode == "p2p" else "group",
                               "name": name if isinstance(name, str) and name.strip() else chat}
    return list(conversations.values())


def _sync_feishu(collector: Collector, client: UserClient, now: int, conversations: list[dict] | None = None) -> str:
    scope = collector.scope()
    groups = set(scope.get("groups", ()))
    private = set(scope.get("private_chats", ()))
    if not groups and not private:
        return "选择要收录的会话并保存"
    rows = conversations if conversations is not None else _feishu_conversations(client.chats(True))
    chats = {row["id"]: row["kind"] for row in rows
             if row["id"] in (private if row["kind"] == "private" else groups)}
    unavailable = len(groups) + len(private) - len(chats)
    failure = ""
    for chat, kind in chats.items():
        enabled_at = _feishu_enabled_at(scope, kind, chat)
        if enabled_at is None:
            continue
        saved = collector.inbox.sync_cursor(kind, chat)
        first = enabled_at // 1000
        cursor = saved[1] if saved and saved[0] == enabled_at else first
        if cursor >= now:
            continue
        try:
            access = "p2p_msg" if kind == "private" else "group_msg"
            client.require_scopes("im:message:readonly", f"im:message.{access}:get_as_user")
            for item in client.history(chat, max(first, cursor - 5), now):
                message = feishu_message(item, kind, chat)
                if message and message.occurred_at is not None and message.occurred_at <= now * 1000:
                    collector.ingest(message)
        except FeishuLoginRequired:
            raise
        except ServiceError as exc:
            failure = str(exc)
        else:
            collector.inbox.save_cursor(kind, chat, enabled_at, now)
    detail = []
    if unavailable:
        detail.append(f"{unavailable} 个已选会话不在用户可同步的列表中")
    if failure:
        detail.append(f"部分会话同步失败，下轮重试 · {failure}")
    return " · ".join(detail)


def _run_feishu(collector: Collector, identifier: str, secret: str) -> None:
    def waiting(url: str) -> None:
        _emit("authorizing", detail="请在浏览器使用你的飞书账号完成授权", authorization_url=url)

    code, verifier = authorize(identifier, waiting)
    client = UserClient(identifier, secret, code, verifier)
    account = client.identity()

    def image(message_id: str, key: str) -> tuple[str, bytes]:
        url = f"{OPEN_API}/im/v1/messages/{quote(message_id, safe='')}/resources/{quote(key, safe='')}?type=image"
        client.require_scopes("im:resource")
        return download_image(url, _FEISHU_IMAGE_DOMAINS, client.access_token())

    collector.connect_account(account, image)
    while True:
        try:
            conversations = _feishu_conversations(client.chats(True))
            detail = _sync_feishu(collector, client, int(time.time()), conversations)
        except FeishuLoginRequired:
            raise
        except ServiceError as exc:
            _emit("reconnecting", account, str(exc))
        else:
            _emit("connected", account, detail, conversations=conversations)
        time.sleep(_FEISHU_POLL_SECONDS)


def _wait_for_parent(napcat: NapCat | None) -> None:
    os.read(sys.stdin.fileno(), 1)
    try:
        if napcat is not None:
            napcat.close()
    finally:
        os._exit(0)  # Also closes blocked SDK calls when the desktop exits.


def main() -> None:
    parser = argparse.ArgumentParser(description="Ohana incoming-message collector")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("app", choices=("qq", "feishu"))
    args = parser.parse_args()
    config = json.loads(sys.stdin.buffer.readline())
    directory = config.get("napcat_directory")
    napcat = NapCat(args.db, directory, config.get("quick_account")) if directory else None
    threading.Thread(target=_wait_for_parent, args=(napcat,), daemon=True).start()
    collector = Collector(args.db, args.app)
    try:
        if napcat is not None:
            napcat.start()
            expected_account = napcat.wait_for_login(lambda qr, detail: _emit("authorizing", detail=detail, qr_png=qr))
            _run_qq(collector, napcat.endpoint, napcat.token, napcat, expected_account)
        else:
            run = _run_qq if args.app == "qq" else _run_feishu
            run(collector, config["identifier"], config["secret"])
    except ImportError:
        _emit("error", collector.account, "请用桌面版的 Python 安装 desktop/requirements.txt")
    except sqlite3.Error:
        _emit("error", collector.account, "无法写入本地消息库")
    except (ServiceError, DispatchError) as exc:
        _emit("error", collector.account, str(exc))
    except Exception:
        _emit("error", collector.account, "连接失败，请检查凭证、平台设置和网络")
    finally:
        if napcat is not None:
            napcat.close()


if __name__ == "__main__":
    main()
