"""Feishu OAuth for the desktop user's read-only message sync."""

import base64
import hashlib
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit

from .._http import ServiceError, request_json

_CALLBACK_HOST = "127.0.0.1"
_CALLBACK_PORT = 18764
_CALLBACK_PATH = "/feishu/callback"
_REDIRECT = f"http://{_CALLBACK_HOST}:{_CALLBACK_PORT}{_CALLBACK_PATH}"
_AUTHORIZE = "https://accounts.feishu.cn/open-apis/authen/v1/authorize"
_TOKEN = "https://accounts.feishu.cn/oauth/v3/token"
OPEN_API = "https://open.feishu.cn/open-apis"
_SCOPES = (
    "im:chat:read im:message:readonly im:message.group_msg:get_as_user "
    "im:message.p2p_msg:get_as_user im:resource offline_access"
)


class FeishuLoginRequired(ServiceError):
    pass


def authorize(app_id: str, notify) -> tuple[str, str]:
    """Open the official login page and return a single verified code and PKCE verifier."""
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    query = urlencode({
        "client_id": app_id, "redirect_uri": _REDIRECT, "response_type": "code",
        "scope": _SCOPES, "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
    })
    url = f"{_AUTHORIZE}?{query}"
    code = None

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # The callback URL contains a one-time authorization code.

        def do_GET(self):
            nonlocal code
            path = urlsplit(self.path)
            if path.path != _CALLBACK_PATH or self.headers.get("Host") != f"{_CALLBACK_HOST}:{_CALLBACK_PORT}":
                self.send_error(404)
                return
            params = parse_qs(path.query)
            if not secrets.compare_digest(params.get("state", [""])[0].encode(), state.encode()):
                self.send_error(403)
                return
            code = params.get("code", [""])[0]
            text = "已收到飞书授权，可返回 Ohana 查看状态。" if code else "本次飞书授权未完成，可返回 Ohana 重试。"
            body = text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class CallbackServer(HTTPServer):
        allow_reuse_address = False

        def get_request(self):
            connection, address = super().get_request()
            connection.settimeout(2)
            return connection, address

    try:
        server = CallbackServer((_CALLBACK_HOST, _CALLBACK_PORT), Callback)
    except OSError as exc:
        raise FeishuLoginRequired("飞书本地授权端口 18764 不可用，请关闭另一个正在授权的 Ohana 窗口") from exc
    with server:
        server.timeout = 0.5
        notify(url)
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
        deadline = time.monotonic() + 180
        while code is None and time.monotonic() < deadline:
            server.handle_request()
    if not code:
        raise FeishuLoginRequired("飞书授权已取消或等待超时，请重新登录")
    return code, verifier


class UserClient:
    def __init__(self, app_id: str, app_secret: str, code: str, verifier: str) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._lock = threading.Lock()
        self._refresh = ""
        self._granted: set[str] | None = None
        self._exchange(grant_type="authorization_code", code=code, code_verifier=verifier, redirect_uri=_REDIRECT)

    def _exchange(self, **params) -> None:
        body = urlencode({"client_id": self._app_id, "client_secret": self._app_secret, **params}).encode("ascii")
        try:
            response = request_json(_TOKEN, headers={"Content-Type": "application/x-www-form-urlencoded"}, body=body)
        except ServiceError as exc:
            cause = exc.__cause__
            if isinstance(cause, HTTPError) and cause.code in (400, 401, 403):
                raise FeishuLoginRequired("飞书拒绝了用户授权，请核对应用权限后重新登录") from exc
            raise
        token, expires = response.get("access_token"), response.get("expires_in")
        if response.get("code") != 0 or not isinstance(token, str) or not token or type(expires) is not int or expires < 1:
            error = response.get("code")
            detail = f"（代码 {error}）" if type(error) is int else ""
            raise FeishuLoginRequired(f"飞书用户授权失败{detail}，请核对应用权限和重定向地址后重新登录")
        self._token = token
        self._expires = time.monotonic() + expires - min(60, expires / 2)
        self._refresh = response.get("refresh_token") or ""
        if isinstance(scope := response.get("scope"), str):
            self._granted = set(scope.split())

    def access_token(self) -> str:
        with self._lock:
            if time.monotonic() >= self._expires:
                if not self._refresh:
                    raise FeishuLoginRequired("飞书用户授权已过期，请重新登录")
                self._exchange(grant_type="refresh_token", refresh_token=self._refresh)
            return self._token

    def _get(self, endpoint: str, params: dict | None = None) -> dict:
        query = f"?{urlencode(params)}" if params else ""
        response = request_json(f"{OPEN_API}/{endpoint}{query}", headers={"Authorization": f"Bearer {self.access_token()}"})
        code = response.get("code")
        if code in (99991663, 99991668, 99991677):
            raise FeishuLoginRequired("飞书用户授权已失效，请重新登录")
        data = response.get("data")
        if code != 0 or not isinstance(data, dict):
            detail = f"（代码 {code}）" if type(code) is int else ""
            raise ServiceError(f"飞书读取失败{detail}，请检查用户权限和会话范围")
        return data

    def identity(self) -> str:
        account = self._get("authen/v1/user_info").get("open_id")
        if not isinstance(account, str) or not account.startswith("ou_") or len(account) > 128:
            raise FeishuLoginRequired("飞书未返回有效的登录用户身份")
        return account

    def require_scopes(self, *scopes: str) -> None:
        if self._granted is not None:
            missing = set(scopes) - self._granted
            if missing:
                raise ServiceError(f"飞书用户未授权 {'、'.join(sorted(missing))}")

    def _pages(self, endpoint: str, params: dict):
        seen = set()
        while True:
            page = self._get(endpoint, params)
            items = page.get("items", [])
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                raise ServiceError("飞书返回了无效的分页数据")
            yield from items
            if not page.get("has_more"):
                return
            token = page.get("page_token")
            if not isinstance(token, str) or not token or token in seen:
                raise ServiceError("飞书返回了无效的分页游标")
            seen.add(token)
            params = {**params, "page_token": token}

    def chats(self, private: bool):
        self.require_scopes("im:chat:read")
        return self._pages("im/v1/chats", {"types": "group,p2p" if private else "group", "page_size": 100})

    def history(self, chat: str, start: int, end: int):
        return self._pages("im/v1/messages", {
            "container_id_type": "chat", "container_id": chat, "start_time": start, "end_time": end,
            "sort_type": "ByCreateTimeAsc", "page_size": 50,
        })
