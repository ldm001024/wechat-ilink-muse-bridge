"""Offline policy and privacy checks using isolated, synthetic accounts."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load_client():
    spec = importlib.util.spec_from_file_location("test_client", ROOT / "ilink.py")
    client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)
    return client


def run(fn, *args, **kwargs):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        code = fn(*args, **kwargs)
    return code, buf.getvalue()


class BridgePolicyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.data = self.base / "data"
        self.state = self.base / "state"
        self.state.mkdir()
        env = mock.patch.dict(os.environ, ILINK_DATA_DIR=str(self.data),
                              ILINK_HOOK_STATE_DIR=str(self.state))
        env.start()
        self.addCleanup(env.stop)
        self.client = load_client()
        transport = mock.patch.object(self.client, "_wechat_open", side_effect=AssertionError("network"))
        self.network = transport.start()
        self.addCleanup(transport.stop)
        self.account = {"ilink_user_id": "scanner", "ilink_bot_id": "bot-1",
                        "bot_token": "fake-token"}
        self.assertEqual(run(self.client._save_login_session, self.account)[0], 0)

    def authorize(self):
        self.client.save_owner("scanner")
        self.client.save_contacts({"scanner": {"context_token": "fake-ctx"},
                                   "retired": {"context_token": "stale-ctx"}})

    def test_login_stdin_and_private_terminal_prompt(self):
        c = self.client
        with mock.patch.object(c, "cmd_login", return_value=0) as login, \
                mock.patch("sys.stdin", io.StringIO("qr-id\n")):
            self.assertEqual(run(c.main, ["ilink.py", "login", "-"]), (0, ""))
            login.assert_called_once_with("qr-id", 300)
        with mock.patch("sys.stdin.isatty", return_value=True), \
                mock.patch.object(c.getpass, "getpass", return_value="123456") as ask:
            self.assertEqual(c._read_login_secret("verify"), "123456")
            ask.assert_called_once_with("verify")

    def test_media_url_must_use_wechat_https(self):
        c = self.client
        c._validate_media_url(c.CDN_BASE_URL)
        for url in ["file:///example", "https://files.example/test", "http://novac2c.cdn.weixin.qq.com"]:
            with self.assertRaises(ValueError):
                c._http_get_range(url)
        self.assertEqual(c._follow_login_redirect("https://example.com/"), {})
        self.network.assert_not_called()

    def test_download_enforces_cap_before_read_and_on_resume(self):
        c = self.client
        fake = mock.MagicMock()
        response = fake.return_value.__enter__.return_value
        response.status = 200
        response.headers = {"Content-Length": "16"}
        with mock.patch.object(c, "_wechat_open", fake), mock.patch.object(c, "MEDIA_MAX_BYTES", 8):
            self.assertEqual(c._http_get_range(c.CDN_BASE_URL), (200, b"", 16, False))
            response.read.assert_not_called()
            response.headers = {}
            response.status = 206
            response.read.return_value = b"data"
            c._http_get_range(c.CDN_BASE_URL, 4)
            response.read.assert_called_once_with(5)

    def test_identity_is_preserved_for_same_login(self):
        c = self.client
        c.save_session(dict(c.load_session(), cursor="cursor-1"))
        self.assertEqual(run(c._save_login_session, dict(self.account, bot_token="new"))[0], 0)
        self.assertEqual(c.load_session()["cursor"], "cursor-1")
        self.assertEqual(c.load_session()["bot_token"], "new")

    def test_identity_switch_fails_before_changing_data(self):
        self.authorize()
        c = self.client
        before = Path(c.SESSION_FILE).read_bytes()
        for field in ["ilink_user_id", "ilink_bot_id"]:
            for value in ["", "different"]:
                other = dict(self.account, bot_token="another")
                other[field] = value
                code, out = run(c._save_login_session, other)
                self.assertNotEqual(code, 0)
                self.assertNotIn("another", out)
                self.assertEqual(Path(c.SESSION_FILE).read_bytes(), before)

    def test_orphaned_owner_not_inherited_by_new_login(self):
        self.authorize()
        Path(self.client.SESSION_FILE).unlink()
        self.assertEqual(run(self.client._save_login_session, self.account)[0], 1)
        self.assertFalse(Path(self.client.SESSION_FILE).exists())

    def test_existing_legacy_session_requires_migration(self):
        self.client.save_session({"bot_token": "legacy"})
        self.assertEqual(run(self.client._save_login_session, self.account)[0], 1)
        self.assertEqual(self.client.load_session(), {"bot_token": "legacy"})

    def test_new_login_cannot_inherit_another_queue(self):
        c = self.client
        Path(c.SESSION_FILE).unlink()
        queue = self.state / "ilink-pending.json"
        queue.write_text('{"msgs":[]}')
        self.assertEqual(run(c._save_login_session, self.account)[0], 1)
        self.assertFalse(Path(c.SESSION_FILE).exists())
        self.assertTrue(queue.exists())

    def test_unverified_messages_do_not_bind(self):
        c = self.client
        def message(user, text, idx):
            return {"message_type": 1, "message_id": idx, "from_user_id": user,
                    "context_token": "dummy", "item_list": [{"type": 1, "text_item": {"text": text}}]}
        c.save_session({"bot_token": "test"})
        batch = {"msgs": [message("other", "hello", 1), message("scanner", "abc123456789", 2)]}
        answer = {"code": 0, "message_id": 3}
        with mock.patch.object(c.secrets, "token_hex", return_value="abc123456789"), \
                mock.patch.object(c, "api", side_effect=[batch] + [answer] * len(c.WELCOME_MESSAGES)):
            code, out = run(c.cmd_bind, 9999)
        self.assertEqual(code, 0)
        self.assertIn("BIND_WAITING:600", out)
        self.assertIn("BIND_CODE:abc123456789", out)
        self.assertEqual(c.load_owner_ids(), {"scanner"})
        for p in self.data.glob("*.json"):
            self.assertNotIn("abc123456789", p.read_text())

    def test_expired_binding_window_rejects_late_answer(self):
        c = self.client
        msg = {"message_type": 1, "from_user_id": "scanner", "context_token": "ctx"}
        with mock.patch.object(c.time, "monotonic", side_effect=[0, 0, 0, 2]), \
                mock.patch.object(c, "api", return_value={"msgs": [msg]}):
            self.assertEqual(run(c.cmd_bind, 1)[0], 3)
        self.assertFalse(c.load_owner_ids())

    def test_empty_or_malformed_allowlist_disables_even_primary(self):
        c = self.client
        for ids in ([], "scanner", [None], {}, ["scanner", 2]):
            c._save_json_atomic(c._owner_path(), {"owner_id": "scanner", "owner_ids": ids})
            self.assertFalse(c.load_owner_ids())
            self.assertEqual(run(c.cmd_bind, 0)[0], 1)

    def test_all_outbound_commands_reject_revoked_user(self):
        self.authorize()
        c = self.client
        with mock.patch.object(c, "_read_export") as reader, mock.patch.object(c, "api") as api:
            for argv in [["send", "retired", "ctx", "hi", "--key", "a"],
                         ["proactive", "retired", "hi"], ["subscribe", "retired"],
                         ["typing", "retired", "start"], ["smoke-test", "--to", "retired"]]:
                self.assertEqual(run(c.main, ["ilink.py"] + argv)[0], 1)
            for media in ["file", "voice", "image", "video"]:
                for argv in [["send-"+media, "retired", "ctx", "private"],
                             ["proactive-"+media, "retired", "private"]]:
                    self.assertEqual(run(c.main, ["ilink.py"] + argv)[0], 1)
            api.assert_not_called()
            reader.assert_not_called()
            self.assertFalse(Path(c.SEND_LEDGER_FILE).exists())

    def test_transport_rechecks_recipient(self):
        self.authorize()
        c = self.client
        for endpoint, body in [("sendmessage", {"msg": {"to_user_id": "retired"}}),
                               ("sendtyping", {"ilink_user_id": "retired"}),
                               ("getconfig", {"ilink_user_id": "retired"}),
                               ("getuploadurl", {"to_user_id": "retired"})]:
            with self.assertRaises(PermissionError):
                c.api("POST", "ilink/bot/" + endpoint, body, "fake")
        self.network.assert_not_called()

    def test_stale_subscription_does_not_trigger_push(self):
        self.authorize()
        c = self.client
        c._save_version_notify({"subscribed": ["retired", "scanner"]})
        with mock.patch.object(c, "cmd_proactive", return_value=0) as push:
            self.assertEqual(c._do_version_notify("v2.1.0", {}), 0)
        self.assertEqual([call.args[0] for call in push.call_args_list], ["scanner"])

    def test_queued_message_rechecked_at_handoff(self):
        self.authorize()
        entries = [{"from_user_id": u, "context_token": "secret", "text": u}
                   for u in ("scanner", "retired")]
        (self.state / "ilink-processing.json").write_text(json.dumps({"msgs": entries}))
        rc, out = run(self.client.main, ["ilink.py", "read-batch"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), {"msgs": [{"from_user_id": "scanner", "text": "scanner"}]})

    def test_worker_paths_exclude_credentials_and_legacy_external_quotes(self):
        self.authorize()
        c = self.client
        good = self.data / "media" / "received.png"
        good.write_bytes(b"image")
        export = self.data / "outbox" / "report.txt"
        export.write_bytes(b"report")
        entries = [{"from_user_id": "scanner", "media_path": c.SESSION_FILE,
                    "quoted_media_path": c.CONTACTS_FILE},
                   {"from_user_id": "scanner", "media_path": str(good),
                    "quoted_media_path": str(export)}]
        (self.state / "ilink-processing.json").write_text(json.dumps({"msgs": entries}))
        rc, out = run(c.cmd_read_batch)
        self.assertEqual(rc, 0)
        blocked, allowed = json.loads(out)["msgs"]
        self.assertNotIn("media_path", blocked)
        self.assertNotIn("quoted_media_path", blocked)
        self.assertIn("media_error", blocked)
        self.assertEqual(allowed, entries[1])

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks")
    def test_media_directory_may_not_be_a_link(self):
        self.authorize()
        c = self.client
        folder = Path(c.MEDIA_DIR)
        folder.rmdir()
        folder.symlink_to(self.data)
        self.assertIsNone(c._worker_media_path(str(folder / "session.json")))
        self.assertEqual(run(c.cmd_prune_media, 0, 0)[0], 1)
        self.assertTrue(Path(c.SESSION_FILE).is_file())

    def test_cached_context_not_in_output_or_audit(self):
        self.authorize()
        c = self.client
        with mock.patch.object(c, "api", return_value={"message_id": 321}) as api:
            code, out = run(c.main, ["ilink.py", "send", "scanner", "@cached", "private-note"])
        self.assertEqual(code, 0)
        self.assertEqual(api.call_args.args[2]["msg"]["context_token"], "fake-ctx")
        audit = Path(c.SEND_AUDIT_FILE).read_text()
        for text in ("private-note", "scanner", "fake-ctx", "fake-token"):
            self.assertNotIn(text, audit + out)

    def test_server_error_does_not_echo_chat_or_tokens(self):
        self.authorize()
        c = self.client
        with mock.patch.object(c, "api", return_value={"code": 1, "errmsg": "private-note"}):
            code, out = run(c.cmd_send, "scanner", "@cached", "hi")
        self.assertEqual(code, 1)
        self.assertNotIn("private-note", out)

    def test_only_staged_files_can_be_sent(self):
        self.authorize()
        c = self.client
        folder = Path(c._outbox_dir())
        good = folder / "report.txt"
        good.write_bytes(b"report")
        self.assertEqual(c._read_export(good), b"report")
        with mock.patch.object(c, "_upload_media") as upload:
            for path in (c.SESSION_FILE, c.CONTACTS_FILE, self.base / "external", folder / ".secret",
                         folder / ".." / "outbox" / "report.txt"):
                self.assertEqual(run(c.cmd_send_media, "scanner", "@cached", str(path), 4)[0], 1)
                self.assertEqual(run(c.cmd_proactive_media, "scanner", str(path), 4)[0], 1)
            upload.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "POSIX file protections")
    def test_export_rejects_links_and_special_files(self):
        c = self.client
        folder = Path(c._outbox_dir())
        (folder / "link").symlink_to(c.SESSION_FILE)
        os.link(c.SESSION_FILE, folder / "hard")
        os.mkfifo(folder / "pipe")
        for filename in ["link", "hard", "pipe"]:
            self.assertIsNone(run(c._read_export, folder / filename)[0])
        folder.rename(self.data / "moved")
        folder.symlink_to(self.data)
        self.assertIsNone(run(c._read_export, folder / "session.json")[0])

    @unittest.skipUnless(os.name == "posix", "POSIX permissions")
    def test_private_from_first_byte_and_after_failure(self):
        c = self.client
        old = os.umask(0)
        try:
            def fail(f):
                self.assertEqual(stat.S_IMODE(os.fstat(f.fileno()).st_mode), 0o600)
                f.write("secret")
                raise RuntimeError
            with self.assertRaises(RuntimeError):
                c._atomic_write(c.SESSION_FILE, fail)
            self.assertFalse(list(self.data.glob(".ilink-*")))
            self.assertEqual(c.load_session()["bot_token"], "fake-token")
            run(c._print_qrcode, {"qrcode": "test", "qrcode_img_content": "data:image/png;base64,eA=="})
            self.assertEqual(stat.S_IMODE((self.data / "qrcode.png").stat().st_mode), 0o600)
        finally:
            os.umask(old)


if __name__ == "__main__":
    unittest.main()
