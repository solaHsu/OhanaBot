import base64
import hashlib
import json
import os
import socket
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from http.client import IncompleteRead
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

from bot.apps._http import ServiceError
from bot.apps.collector import Collector, ImageRejected, _qq_image, _sync_feishu, download_image, qq_conversations, qq_message
from bot.apps.connections import Connections, bind_account, connection_credentials
from bot.apps.desktop import dispatch
from bot.apps.feishu.user import FeishuLoginRequired, UserClient, authorize
from bot.apps.inbox import IncomingMessage, archive_path, archive_stats
from bot.apps.napcat import NapCat, napcat_profile
from bot.core import DispatchError


class ExternalInboxTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name) / "workspace.sqlite3"

    def scope(self, app, groups, *, private=False, private_chats=None, account=None):
        payload = {"app": app, "groups": groups, "scope_account": account}
        if private_chats is None:
            payload["accept_private"] = private
        else:
            payload["private_chats"] = private_chats
        result = dispatch(self.workspace, {"action": "save_app", "payload": payload})
        self.assertNotIn("error", result)

    def test_per_account_archive_deduplicates_messages_and_keeps_images_in_the_same_database(self):
        self.scope("qq", ["123"], private=True)
        self.scope("feishu", ["123"])
        qq = Collector(self.workspace, "qq")
        other_qq = Collector(self.workspace, "qq")
        feishu = Collector(self.workspace, "feishu")
        png = b"\x89PNG\r\n\x1a\nexample image bytes"

        def fetch(_message_id, _url):
            return "image/png", png

        with patch("bot.apps.collector._emit"), patch.object(Collector, "_collect_images"):
            qq.connect_account("1001", fetch)
            other_qq.connect_account("1002", fetch)
            feishu.connect_account("cli_feishu", fetch)
        incoming = IncomingMessage("group", "123", "1", "7", 20_000, "QQ 文本", ("image-ref",))
        qq.ingest(incoming)
        qq.ingest(incoming)
        qq.ingest(IncomingMessage("group", "999", "2", "7", 20_000, "未授权的群", ()))
        qq.ingest(IncomingMessage("private", "7", "3", "7", 20_000, "旧开关不授权任何私聊", ()))
        bind_account(self.workspace, "qq", "1001")
        self.scope("qq", ["123"], account="1001")
        qq.ingest(IncomingMessage("private", "7", "3", "7", 20_000, "未开启私聊", ()))
        bind_account(self.workspace, "qq", "1002")
        other_qq.ingest(IncomingMessage("private", "7", "3", "7", 20_000, "另一个账号未授权", ()))
        self.assertEqual(archive_stats(other_qq.inbox.path)["messages"], 0)
        self.scope("qq", ["123"], account="1002")
        other_qq.ingest(IncomingMessage("group", "123", "1", "7", 20_000, "第二个 QQ 账号", ()))
        feishu.ingest(IncomingMessage("group", "123", "1", "7", int(time.time() * 1000), "飞书文本", ()))

        job = qq.inbox.next_image()
        with patch.object(qq.inbox, "next_image", side_effect=[job, StopIteration]):
            with self.assertRaises(StopIteration):
                qq._collect_images(fetch)
        qq_path = archive_path(self.workspace, "qq", "1001")
        with closing(sqlite3.connect(qq_path)) as db:
            self.assertEqual(db.execute("SELECT text FROM messages").fetchall(), [("QQ 文本",)])
            self.assertEqual(db.execute("SELECT mime_type, content, reference FROM images").fetchall(), [("image/png", png, None)])
        self.assertEqual(archive_stats(qq_path)["images"], 1)
        for collector, expected in [(other_qq, "第二个 QQ 账号"), (feishu, "飞书文本")]:
            self.assertNotEqual(collector.inbox.path, qq_path)
            with closing(sqlite3.connect(collector.inbox.path)) as db:
                self.assertEqual(db.execute("SELECT text FROM messages").fetchall(), [(expected,)])

        bind_account(self.workspace, "qq", "1001")
        self.scope("qq", [], private_chats=["7"], account="1001")
        qq.ingest(IncomingMessage("private", "7", "3", "7", 20_000, "已开启私聊", ()))
        qq.ingest(IncomingMessage("private", "8", "4", "8", 20_000, "未勾选的联系人", ()))
        self.assertEqual(archive_stats(qq_path)["messages"], 2)
        data = dispatch(self.workspace, {"action": "load"})["data"]
        self.assertEqual(data["apps"]["qq"]["private_chats"], ["7"])
        self.assertEqual(data["messages"], [])
        self.assertNotIn("飞书文本", json.dumps(data, ensure_ascii=False))

    def test_truncated_image_is_queued_for_retry_without_stopping_the_next_download(self):
        self.scope("qq", ["123"])
        collector = Collector(self.workspace, "qq")
        fetch = Mock(side_effect=[IncompleteRead(b"part"), ("image/png", b"image")])
        with patch("bot.apps.collector._emit"), patch.object(Collector, "_collect_images"):
            collector.connect_account("1001", fetch)
        collector.ingest(IncomingMessage("group", "123", "1", "7", None, "", ("one", "two")))
        find_job = collector.inbox.next_image

        def next_image():
            job = find_job()
            if job is None:
                raise StopIteration
            return job

        with patch.object(collector.inbox, "next_image", side_effect=next_image):
            with self.assertRaises(StopIteration):
                collector._collect_images(fetch)
        stats = archive_stats(collector.inbox.path)
        self.assertEqual((stats["images"], stats["pending_images"]), (1, 1))

    def test_gateway_account_and_image_targets_are_checked(self):
        event = {"post_type": "message", "message_type": "private", "message_id": 15,
                 "self_id": 1001, "user_id": 7, "time": 123, "message": [
                     {"type": "text", "data": {"text": "你看"}},
                     {"type": "image", "data": {"url": "https://gchat.qpic.cn/test"}},
                 ]}
        message = qq_message(event, "1001")
        self.assertEqual((message.channel_type, message.occurred_at, message.text), ("private", 123000, "你看[图片]"))
        self.assertEqual(message.images, ("https://gchat.qpic.cn/test",))
        with self.assertRaisesRegex(RuntimeError, "账号已变化"):
            qq_message(event, "1002")

        for url in ("file:///local.png", "http://127.0.0.1/example.png", "https://qpic.cn.example.org/file"):
            with self.assertRaises(ImageRejected):
                download_image(url, ("qpic.cn",))
        self.assertEqual(connection_credentials("qq", "ws://127.0.0.1:3001", "local-token"),
                         ("ws://127.0.0.1:3001", "local-token"))
        for url in ("ws://example.org", "wss://example.org/?access_token=secret", "wss://user:secret@example.org"):
            with self.assertRaises(DispatchError):
                connection_credentials("qq", url, "")

    def test_onebot_catalog_keeps_names_and_separates_groups_from_contacts(self):
        self.assertEqual(qq_conversations("group", [
            {"group_id": 42, "group_name": "试验群"}, None, {"group_id": "invalid", "group_name": "忽略"},
        ]), [{"id": "42", "kind": "group", "name": "试验群"}])
        self.assertEqual(qq_conversations("private", [
            {"user_id": 42, "remark": "我的备注", "nickname": "昵称"}, {"user_id": 9, "nickname": "同事"},
        ]), [{"id": "42", "kind": "private", "name": "我的备注"}, {"id": "9", "kind": "private", "name": "同事"}])

    def test_openqq_images_use_only_the_connected_local_gateway_media_path(self):
        gateway = "ws://127.0.0.1:3001/"
        resource = "http://127.0.0.1:3001/openqq/media/" + "a" * 64
        media = resource + "/test.jpg"
        jpeg = b"\xff\xd8\xfftest image"
        response = BytesIO(jpeg)
        response.headers = {"Content-Length": str(len(jpeg))}
        with patch("bot.apps.collector.build_opener") as build_opener:
            build_opener.return_value.open.return_value = response
            self.assertEqual(_qq_image(gateway, "1", media), ("image/jpeg", jpeg))
            request = build_opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, resource)
            self.assertFalse(request.header_items())
            proxy, redirect = build_opener.call_args.args
            self.assertEqual(proxy.proxies, {})
            with self.assertRaises(ImageRejected):
                redirect.redirect_request(None, None, 302, "", {}, "http://127.0.0.1:5700/")
            for endpoint, url in [
                ("wss://gateway.example", media), (gateway, media.replace(":3001", ":5700")),
                (gateway, media.replace("127.0.0.1", "127.0.0.2")),
                ("ws://localhost:3001/", media), (gateway, media + "/another.jpg"),
                (gateway, media.replace("a" * 64, "..")), (gateway, media + "?url=other"),
            ]:
                with self.subTest(endpoint=endpoint, url=url), self.assertRaises(ImageRejected):
                    _qq_image(endpoint, "1", url)
            self.assertEqual(build_opener.call_count, 1)

    @unittest.skipUnless(os.name == "nt", "NapCat Windows profile locking")
    def test_managed_napcat_second_process_cannot_replace_active_profile(self):
        first = NapCat(self.workspace, str(self.workspace.parent / "napcat"))
        second = NapCat(self.workspace, str(first.directory))
        child = Mock()
        child.poll.return_value = None
        child.stdout = BytesIO()
        with patch("bot.apps.napcat.subprocess.Popen", return_value=child) as start:
            try:
                first.start()
                settings = first.profile / "config" / "onebot11.json"
                original = settings.read_bytes()
                with self.assertRaisesRegex(DispatchError, "已在运行 NapCat"):
                    second.start()
                self.assertEqual(settings.read_bytes(), original)
                self.assertEqual(start.call_count, 1)
            finally:
                second.close()
                first.close()
        child.terminate.assert_called_once()

    def test_managed_napcat_reports_scan_error_and_refresh_without_raw_log_data(self):
        napcat = NapCat(self.workspace, str(self.workspace.parent))
        for line, phase in [
            ("[Core] [Login] 二维码已被扫描，等待确认...", "confirm"),
            ("[Core] [Login] Login Error,ErrType:  1  ErrCode: 3", "refresh"),
            ("二维码已保存到 [private path]", "scan"),
            ("[Core] [Login] Login Error , ErrInfo: private details", "rejected"),
            ("当前账号([private id])已登录,无法重复登录", "duplicate"),
            ("[NapCat] 已通知主进程登录成功", "connecting"),
        ]:
            with self.subTest(phase=phase):
                napcat._read_login_status(BytesIO(("\x1b[33m" + line + "\x1b[0m\n").encode("utf-8")))
                self.assertEqual(napcat._login_phase, phase)

    def test_desktop_restores_verified_managed_account_until_explicit_disconnect(self):
        connections = Connections(self.workspace)
        dispatch(self.workspace, {"action": "load"})
        bind_account(self.workspace, "qq", "1001", managed_qq=True)
        bind_account(self.workspace, "qq", "1002")
        with patch.object(connections, "start_napcat") as start:
            dispatch(self.workspace, {"action": "load"}, connections)
            start.assert_called_once_with("1001", restore=True)
            start.reset_mock()
            dispatch(self.workspace, {"action": "disconnect_app", "payload": {"app": "qq"}}, connections)
            dispatch(self.workspace, {"action": "load"}, connections)
            start.assert_not_called()
            dispatch(self.workspace, {"action": "connect_app", "payload": {"app": "qq", "mode": "napcat"}}, connections)
            start.assert_called_once_with("1001")
            start.reset_mock()
            dispatch(self.workspace, {"action": "connect_app", "payload": {"app": "qq", "mode": "napcat_scan"}}, connections)
            start.assert_called_once_with(force_scan=True)

    def test_desktop_reuses_legacy_account_only_if_its_managed_profile_exists(self):
        connections = Connections(self.workspace)
        dispatch(self.workspace, {"action": "load"})
        bind_account(self.workspace, "qq", "1001")
        request = {"action": "connect_app", "payload": {"app": "qq", "mode": "napcat"}}
        with patch.object(connections, "start_napcat") as start:
            dispatch(self.workspace, request, connections)
            start.assert_called_once_with(None)
            config = napcat_profile(self.workspace) / "config" / "onebot11_1001.json"
            config.parent.mkdir(parents=True)
            config.touch()
            start.reset_mock()
            dispatch(self.workspace, request, connections)
            start.assert_called_once_with("1001")

    def test_managed_restore_rechecks_disconnect_before_spawning(self):
        connections = Connections(self.workspace)
        dispatch(self.workspace, {"action": "load"})
        bind_account(self.workspace, "qq", "1001", managed_qq=True)

        def validate(*_args, **_kwargs):
            connections.stop("qq", pause_restore=True)
            return self.workspace.parent

        with (patch("bot.apps.connections.napcat_directory", side_effect=validate),
              patch("bot.apps.connections.subprocess.Popen") as start):
            connections.start_napcat("1001", restore=True)
            start.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "NapCat Windows profile locking")
    def test_managed_napcat_uses_local_quick_login_and_accepts_a_fresh_qr_fallback(self):
        napcat = NapCat(self.workspace, str(self.workspace.parent), "1001")
        child = Mock()
        child.poll.return_value = None
        child.stdout = BytesIO()
        with patch("bot.apps.napcat.subprocess.Popen", return_value=child) as start:
            try:
                napcat.start()
                self.assertEqual(start.call_args.args[0][-2:], ["-q", "1001"])
                self.assertEqual(start.call_args.kwargs["env"]["NAPCAT_QQ_DATA_DIR"], str(napcat.profile / "qq"))
                with patch("bot.apps.napcat.socket.socket") as socket_factory:
                    connection = socket_factory.return_value.__enter__.return_value
                    connection.connect_ex.return_value = 0
                    update = Mock()
                    self.assertEqual(napcat.wait_for_login(update), "1001")
                    update.assert_not_called()
                    napcat.qr.parent.mkdir()
                    png = b"\x89PNG\r\n\x1a\nsample\x00\x00\x00\x00IEND\xaeB\x60\x82"
                    napcat.qr.write_bytes(png)
                    connection.connect_ex.side_effect = [1, 0]
                    with patch("bot.apps.napcat.time.sleep"):
                        self.assertIsNone(napcat.wait_for_login(update))
                    update.assert_called_once_with(base64.b64encode(png).decode(), "请用手机 QQ 扫码并确认登录")
            finally:
                napcat.close()

    def test_feishu_oauth_callback_rejects_wrong_state_and_uses_pkce(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        redirect = f"http://127.0.0.1:{port}/feishu/callback"
        failures, opened = [], []

        def browser(url):
            try:
                state = parse_qs(urlsplit(url).query)["state"][0]
                bad = f"{redirect}?{urlencode({'state': 'wrong', 'code': 'rejected'})}"
                with self.assertRaises(HTTPError) as error:
                    urlopen(bad, timeout=2).close()
                self.assertEqual(error.exception.code, 403)
            except Exception as exc:
                failures.append(exc)
            finally:
                with urlopen(f"{redirect}?{urlencode({'state': state, 'code': 'accepted'})}", timeout=2) as response:
                    response.read()

        with (patch("bot.apps.feishu.user._CALLBACK_PORT", port), patch("bot.apps.feishu.user._REDIRECT", redirect),
              patch("bot.apps.feishu.user.webbrowser.open", side_effect=browser)):
            code, verifier = authorize("cli_test", opened.append)
        self.assertEqual(failures, [])
        self.assertEqual(code, "accepted")
        params = parse_qs(urlsplit(opened[0]).query)
        self.assertEqual(params["redirect_uri"], [redirect])
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertEqual(params["code_challenge"], [base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")])
        self.assertNotIn("client_secret", params)

    def test_feishu_user_token_syncs_authorized_conversations_and_keeps_failed_window(self):
        with patch("time.time", return_value=120):
            self.scope("feishu", ["oc_group", "oc_private"])
        collector = Collector(self.workspace, "feishu")
        message = {
            "sender": {"id": "ou_sender"}, "message_id": "om_message", "chat_id": "oc_group", "create_time": "123000",
            "msg_type": "post", "body": {"content": json.dumps({"title": "上线", "content": [[
                    {"tag": "text", "text": "图片如下"}, {"tag": "img", "image_key": "img_example"},
            ]]}, ensure_ascii=False)},
        }
        queries, grants = [], []
        fail_page = True

        def api(url, *, headers=None, body=None):
            params = parse_qs(urlsplit(url).query)
            path = urlsplit(url).path
            if path == "/oauth/v3/token":
                grants.append(parse_qs(body.decode()))
                return {"code": 0, "access_token": "test-user-token", "refresh_token": "test-refresh", "expires_in": 7200}
            self.assertEqual(headers, {"Authorization": "Bearer test-user-token"})
            if path.endswith("/user_info"):
                return {"code": 0, "data": {"open_id": "ou_personal_account"}}
            if path.endswith("/chats"):
                return {"code": 0, "data": {"items": [
                    {"chat_id": "oc_group", "chat_mode": "group"},
                    {"chat_id": "oc_private", "chat_mode": "p2p"},
                ]}}
            queries.append(params)
            if params["container_id"] == ["oc_private"]:
                return {"code": 0, "data": {"items": [
                    {**message, "chat_id": "oc_private", "message_id": "om_before_opt_in", "create_time": "154999"},
                    {**message, "chat_id": "oc_private", "message_id": "om_first_private", "create_time": "160000"},
                    {**message, "chat_id": "oc_private", "message_id": "om_disabled_gap", "create_time": "171000"},
                ]}}
            if params.get("page_token") == ["second"]:
                if fail_page:
                    raise ServiceError("网络中断")
                return {"code": 0, "data": {"items": []}}
            return {"code": 0, "data": {"items": [message, {**message, "chat_id": "oc_private"}],
                                         "has_more": True, "page_token": "second"}}

        with (patch("bot.apps.feishu.user.request_json", side_effect=api), patch("bot.apps.collector._emit"),
              patch.object(Collector, "_collect_images")):
            client = UserClient("cli_example", "test-secret", "test-code", "test-verifier")
            with patch("time.time", return_value=120):
                collector.connect_account(client.identity(), Mock())
            _sync_feishu(collector, client, 120)
            self.assertEqual(queries, [])
            self.assertIn("下轮重试", _sync_feishu(collector, client, 135))
            self.assertIsNone(collector.inbox.sync_cursor("group", "oc_group"))
            fail_page = False
            self.assertIn("1 个已选会话", _sync_feishu(collector, client, 150))
            self.assertEqual(collector.inbox.sync_cursor("group", "oc_group"), (120_000, 150))
            self.assertTrue(all(query["container_id"] == ["oc_group"] for query in queries))
            with patch("time.time", return_value=155):
                self.scope("feishu", ["oc_group"], private_chats=["oc_private", "oc_missing"], account="ou_personal_account")
            self.assertIn("1 个已选会话", _sync_feishu(collector, client, 165))
            with patch("time.time", return_value=170):
                self.scope("feishu", ["oc_group"], account="ou_personal_account")
            with patch("time.time", return_value=180):
                self.scope("feishu", ["oc_group"], private_chats=["oc_private"], account="ou_personal_account")
            _sync_feishu(collector, client, 195)
            self.assertEqual(collector.inbox.sync_cursor("private", "oc_private"), (180_000, 195))
            client._expires = 0
            self.assertEqual(client.access_token(), "test-user-token")
        self.assertEqual(grants[0]["grant_type"], ["authorization_code"])
        self.assertEqual(grants[0]["code_verifier"], ["test-verifier"])
        self.assertEqual(grants[1]["grant_type"], ["refresh_token"])
        self.assertEqual(collector.inbox.path, archive_path(self.workspace, "feishu", "ou_personal_account"))

        with closing(sqlite3.connect(collector.inbox.path)) as db:
            self.assertEqual(db.execute("SELECT text, sender_id, occurred_at FROM messages WHERE channel_type = 'group'").fetchall(),
                             [("上线\n图片如下[图片]", "ou_sender", 123000)])
            self.assertEqual(db.execute("SELECT message_id FROM messages WHERE channel_type = 'private'").fetchall(),
                             [("om_first_private",)])
            self.assertEqual(db.execute("SELECT reference, state FROM images").fetchall(), [("img_example", "pending")] * 2)

    def test_feishu_rejected_refresh_requires_login(self):
        def revoked(*args, **kwargs):
            raise ServiceError("HTTP 400") from HTTPError("https://accounts.feishu.cn/", 400, "invalid grant", {}, None)

        with patch("bot.apps.feishu.user.request_json", return_value={
            "code": 0, "access_token": "user", "refresh_token": "refresh", "expires_in": 7200,
        }):
            client = UserClient("cli_example", "secret", "code", "verifier")
        client._expires = 0
        with patch("bot.apps.feishu.user.request_json", side_effect=revoked):
            with self.assertRaises(FeishuLoginRequired):
                client.access_token()
