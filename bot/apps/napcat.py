"""Run a local NapCat Windows Node distribution as an Ohana child process."""

import base64
import json
import os
import re
import secrets
import socket
import subprocess
import threading
import time
from hashlib import file_digest
from pathlib import Path

from bot.core import DispatchError

_HOST = "127.0.0.1"
_FILES = ("node.exe", "index.js", "wrapper.node", "napcat/napcat.mjs")
_NAPCAT_4_18_42 = "7967149b1c4f3d30e0506c842f84b7b925c2d361e3c9c75ebf0d4ff24dbdedaa"
_PNG_HEADER = b"\x89PNG\r\n\x1a\n"
_PNG_END = b"\x00\x00\x00\x00IEND\xaeB\x60\x82"
_ANSI = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")
_LOGIN_MESSAGES = {
    "quick": "正在恢复上次的 QQ 登录",
    "scan": "请用手机 QQ 扫码并确认登录",
    "confirm": "已扫码，请在手机 QQ 确认登录",
    "refresh": "二维码已过期，正在刷新",
    "rejected": "QQ 返回了登录错误，请查看手机 QQ 的提示",
    "duplicate": "QQ 提示该账号已登录，无法重复登录",
    "connecting": "QQ 登录已确认，正在连接会话",
}


def is_qq_account(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value) is not None


def napcat_profile(database: Path) -> Path:
    return database.with_suffix(database.suffix + ".apps") / "napcat"


def napcat_directory(database: Path, *, verify_version: bool = False) -> Path:
    if os.name != "nt":
        raise DispatchError("NapCat 扫码登录需要 Windows 便携版")
    path = Path(os.environ.get("OHANA_NAPCAT_DIR") or database.parent / "napcat")
    if not path.is_absolute() or str(path).startswith(("\\\\", "//")):
        raise DispatchError("请选择本机 NapCat Windows Node 便携目录")
    try:
        path = path.resolve()
        if not str(path).startswith("\\\\") and all((path / name).is_file() for name in _FILES):
            if (path / "napcat/config/.env").exists():
                raise DispatchError("请选择未自定义 .env 的 NapCat 便携包，以使用 Ohana 的独立登录目录")
            if verify_version:
                with (path / "napcat/napcat.mjs").open("rb") as script:
                    if file_digest(script, "sha256").hexdigest() != _NAPCAT_4_18_42:
                        raise DispatchError("扫码登录当前支持 NapCat v4.18.42 Windows Node 便携包")
            return path
    except OSError:
        pass
    raise DispatchError("找不到完整的 NapCat Windows Node 便携目录")


class NapCat:
    def __init__(self, database: Path, directory: str, quick_account: str | None = None) -> None:
        self.directory = Path(directory)
        self.profile = napcat_profile(database)
        self.qr = self.profile / "cache" / "qrcode.png"
        self.quick_account = quick_account if is_qq_account(quick_account) else None
        self.token = secrets.token_hex(24)
        self.port = 0
        self._lock = threading.Lock()
        self._process = None
        self._profile_lock = None
        self._closed = False
        self._login_phase = "quick" if self.quick_account else "scan"

    @property
    def endpoint(self) -> str:
        return f"ws://{_HOST}:{self.port}"

    def start(self) -> None:
        import msvcrt

        config = self.profile / "config"
        config.mkdir(parents=True, exist_ok=True)
        with self._lock:
            if self._closed:
                return
            profile_lock = (self.profile / "running.lock").open("a+b")
            try:
                msvcrt.locking(profile_lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                profile_lock.close()
                raise DispatchError("该工作区已在运行 NapCat，请先断开另一个 Ohana 窗口") from exc
            self._profile_lock = profile_lock
            self._launch(config)

    def _launch(self, config: Path) -> None:
        self.qr.unlink(missing_ok=True)
        with socket.socket() as listener:
            listener.bind((_HOST, 0))
            self.port = listener.getsockname()[1]
        onebot = {"network": {"websocketServers": [{"name": "Ohana", "enable": True,
                   "host": _HOST, "port": self.port, "token": self.token, "messagePostFormat": "array"}]}}
        # The managed profile only contains configuration owned by Ohana.
        for settings in (config / "onebot11.json", *config.glob("onebot11_*.json")):
            settings.write_text(json.dumps(onebot), encoding="utf-8")
        (config / "webui.json").write_text(json.dumps({"host": _HOST, "disableWebUI": True}), encoding="utf-8")
        env = {name: value for name, value in os.environ.items() if not name.upper().startswith("NAPCAT_")}
        env.update(NAPCAT_WORKDIR=str(self.profile), NAPCAT_QQ_DATA_DIR=str(self.profile / "qq"),
                   NAPCAT_DISABLE_MULTI_PROCESS="1")
        command = [str(self.directory / "node.exe"), str(self.directory / "index.js")]
        if self.quick_account:
            command.extend(("-q", self.quick_account))
        self._process = subprocess.Popen(
            command, cwd=self.directory, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        threading.Thread(target=self._read_login_status, args=(self._process.stdout,), daemon=True).start()

    def _read_login_status(self, output) -> None:
        with output:
            for raw in output:
                line = _ANSI.sub(b"", raw).decode("utf-8", "replace")
                if "二维码已保存到" in line:
                    self._login_phase = "scan"
                elif "已登录,无法重复登录" in line:
                    self._login_phase = "duplicate"
                elif "[Core] [Login]" in line:
                    if "二维码已被扫描" in line:
                        self._login_phase = "confirm"
                    elif "Login Error" in line:
                        expired = re.search(r"ErrType:\s*1\s+ErrCode:\s*3\b", line)
                        self._login_phase = "refresh" if expired else "rejected"
                elif "已通知主进程登录成功" in line:
                    self._login_phase = "connecting"

    def require_running(self) -> None:
        if self._process is None or self._process.poll() is not None:
            raise DispatchError("NapCat 已退出，请核对便携包版本后重试")

    def wait_for_login(self, on_change) -> str | None:
        qr = b""
        reported = None
        showed_qr = False
        startup_deadline = time.monotonic() + 45
        login_deadline = time.monotonic() + 300
        while True:
            self.require_running()
            with socket.socket() as connection:
                connection.settimeout(0.3)
                if connection.connect_ex((_HOST, self.port)) == 0:
                    return None if showed_qr else self.quick_account
            try:
                with self.qr.open("rb") as image:
                    content = image.read(128 * 1024 + 1)
            except OSError:
                content = b""
            if (0 < len(content) <= 128 * 1024 and content.startswith(_PNG_HEADER) and content.endswith(_PNG_END)):
                qr = content
            phase = self._login_phase
            if phase == "quick" and qr:
                phase = "scan"  # NapCat falls back to a fresh QR when its saved session is unavailable.
            state = (qr if phase == "scan" else b"", phase)
            if (qr or phase != "scan") and state != reported:
                reported = state
                showed_qr = showed_qr or bool(state[0])
                on_change(base64.b64encode(state[0]).decode("ascii"), _LOGIN_MESSAGES[phase])
            now = time.monotonic()
            if not qr and now >= startup_deadline:
                if phase == "quick":
                    raise DispatchError("QQ 快速登录等待超时，请选择重新扫码")
                raise DispatchError("NapCat 启动后未生成二维码，请重试")
            if now >= login_deadline:
                if phase in ("confirm", "rejected", "duplicate", "connecting"):
                    raise DispatchError(f"{_LOGIN_MESSAGES[phase]}，连接等待已超时")
                raise DispatchError("等待 QQ 扫码确认超时，请重新登录")
            time.sleep(0.5)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            process = self._process
            try:
                if process is not None and process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=0.8)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=0.8)
            finally:
                if self._profile_lock is not None:
                    self._profile_lock.close()
                    self._profile_lock = None
