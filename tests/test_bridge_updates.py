"""Exercise real Git objects, filesystem swaps and the hook without network or WeChat."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import bridge_updates as updates


def message(text, mid=1, sender="owner"):
    return {"message_type": 1, "from_user_id": sender, "context_token": "private",
            "message_id": mid, "item_list": [{"type": 1, "text_item": {"text": text}}]}


class ManagedUpdates(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "deployment with spaces"
        self.source = self.base / "source"
        self.data = self.base / "data"
        self.state = self.base / "state"
        self.state.mkdir()
        self.env = mock.patch.dict(os.environ, ILINK_DATA_DIR=str(self.data),
                                   ILINK_HOOK_STATE_DIR=str(self.state),
                                   ILINK_MANAGED_ROOT=str(self.root),
                                   HATCH_HOOK_DRY_RUN="0")
        self.env.start()
        self.addCleanup(self.env.stop)
        self.source.mkdir()
        for name in updates.FILES:
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, path)
        self.git("init", "-q", "-b", updates.BRANCH)
        self.old = self.commit()
        self.fetches = []
        real = updates._run

        def local(argv, **kwargs):
            if "fetch" in argv:
                self.assertEqual(argv[-2:], [
                    "https://github.com/ldm001024/wechat-ilink-muse-bridge.git",
                    "+refs/heads/codex/phase1-wechat-hardening:refs/bridge/candidate"])
                self.assertEqual(kwargs["env"]["GIT_ALLOW_PROTOCOL"], "https")
                self.assertEqual(kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")
                self.assertIn("http.followRedirects=false", argv)
                self.fetches.append(argv)
                argv = [*argv[:-2], str(self.source), argv[-1]]
                kwargs["env"]["GIT_ALLOW_PROTOCOL"] = "file"
            return real(argv, **kwargs)

        self.patch(updates, "_run", local)
        with mock.patch.object(updates, "__file__", str(self.source / "bridge_updates.py")):
            self.assertEqual(updates.init(self.root), self.old)
        self.patch(updates, "__file__", str(self.root / "current/bridge_updates.py"))
        spec = importlib.util.spec_from_file_location("managed_ilink", ROOT / "ilink.py")
        self.client = importlib.util.module_from_spec(spec)
        self.patch_dict(sys.modules, {spec.name: self.client})
        spec.loader.exec_module(self.client)
        self.client.save_session({"bot_token": "credential", "ilink_bot_id": "bot", "cursor": "c"})
        (self.data / "owner.json").write_text(json.dumps(
            {"owner_id": "owner", "owner_ids": ["owner", "secondary"]}))
        self.client.save_contacts({"owner": {"context_token": "private"}})
        self.sent = []
        self.inbound = []

        def fake_api(method, path, body, **kwargs):
            if path == "ilink/bot/getupdates":
                return {"msgs": self.inbound, "get_updates_buf": "c2"}
            self.assertEqual(path, "ilink/bot/sendmessage")
            self.assertEqual(body["msg"]["to_user_id"], "owner")
            self.sent.append(body["msg"]["item_list"][0]["text_item"]["text"])
            return {"code": 0, "message_id": 500 + len(self.sent)}

        self.client.api = fake_api
        self.new = self.commit("AGENTS.md", "# reviewed change\n")

    def patch(self, obj, name, value):
        p = mock.patch.object(obj, name, value)
        p.start()
        self.addCleanup(p.stop)

    def patch_dict(self, obj, mapping):
        p = mock.patch.dict(obj, mapping)
        p.start()
        self.addCleanup(p.stop)

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Test",
                                        "-c", "user.email=test@example.invalid",
                                        "-c", "commit.gpgsign=false", *args],
                                       cwd=self.source, text=True).strip()

    def commit(self, name=None, value=None):
        if name:
            (self.source / name).write_text(value)
        self.git("add", ".")
        self.git("commit", "-qm", "Remote subject must never reach chat")
        return self.git("rev-parse", "HEAD")

    def poll(self, *messages, managed=True):
        self.inbound = list(messages)
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            args = ["ilink.py", "poll"] + (["--managed-hook"] if managed else [])
            self.assertEqual(self.client.main(args), 0)
        return json.loads(buf.getvalue())

    def offer(self):
        result = self.poll(message(updates.CHECK))
        self.assertEqual(result["msgs"], [])
        self.assertEqual(result["commit"]["ids"], ["1"])
        self.assertIn(self.new[:12], self.sent[-1])
        self.assertNotIn("Remote subject", self.sent[-1])
        self.assertEqual(updates._active(self.root), self.old)

    def test_two_messages_switch_preserve_state_and_replay_once(self):
        (self.data / "chatlog.md").write_text("private history")
        before = (self.data / "session.json").read_bytes()
        self.offer()
        confirm = message(updates.CONFIRM, 2)
        res = self.poll(confirm, message("ordinary", 3))
        self.assertEqual([m["text"] for m in res["msgs"]], ["ordinary"])
        self.assertEqual(res["commit"]["ids"], ["2", "3"])
        self.assertIn("自检通过", self.sent[-1])
        self.assertEqual(updates._active(self.root), self.new)
        self.assertEqual((self.root / "current/AGENTS.md").read_text(), "# reviewed change\n")
        self.assertTrue((self.root / "releases" / self.old / "ilink.py").is_file())
        self.assertEqual((self.data / "session.json").read_bytes(), before)
        self.assertEqual((self.data / "chatlog.md").read_text(), "private history")
        self.poll(confirm)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(len(self.fetches), 3)
        self.poll(message(updates.CHECK, 4))
        self.assertIn("最新版本", self.sent[-1])

    def test_only_current_primary_direct_text_from_live_managed_poll(self):
        self.poll(message(updates.CHECK, 1, "secondary"), message(updates.CHECK, 2, "unknown"))
        self.assertFalse(self.sent)
        quoted = message(updates.CONFIRM, 3)
        quoted["item_list"][0]["ref_msg"] = {"title": "quoted"}
        voice = message(updates.CONFIRM, 4)
        voice["item_list"] = [{"type": 3, "voice_item": {"text": updates.CONFIRM}}]
        extra = message(updates.CONFIRM, 5)
        extra["item_list"].append(message("more")["item_list"][0])
        for m in (quoted, voice, extra, message("好"), message("安装更新"),
                  message(updates.CONFIRM + " v3"), message(updates.CHECK + " https://example.com")):
            self.assertIsNone(updates.command_for(m))
        self.poll(message(updates.CHECK), managed=False)
        with mock.patch.dict(os.environ, HATCH_HOOK_DRY_RUN="1"):
            self.poll(message(updates.CHECK))
            self.assertNotEqual(self.client.main(["ilink.py", "fork-notify"]), 0)
        self.assertEqual(len(self.fetches), 1)
        self.assertFalse(self.sent)
        self.poll(message(updates.CHECK), message(updates.CONFIRM, 2))
        self.assertIn("分开", self.sent[-1])
        self.assertEqual(len(self.fetches), 1)

    def test_revoke_primary_and_relogin_invalidate(self):
        self.offer()
        (self.data / "owner.json").write_text('{"owner_id":"owner","owner_ids":["secondary"]}')
        self.poll(message(updates.CONFIRM, 2))
        self.assertEqual(len(self.sent), 1)
        self.client.save_owner("owner")
        self.client.save_session({"bot_token": "rotated"})
        self.poll(message(updates.CONFIRM, 3))
        self.assertEqual(self.sent[-1], updates.RECHECK)
        self.assertEqual(updates._active(self.root), self.old)

    def test_error_responses_cannot_trigger_confirmation(self):
        self.offer()
        for field in ("code", "ret", "errcode"):
            response = {field: 1, "msgs": [message(updates.CONFIRM, 2)]}
            with mock.patch.object(self.client, "api", return_value=response), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(self.client.cmd_poll(managed=True), 1)
                self.assertIn("POLL_ERROR", output.getvalue())
        self.assertEqual(len(self.fetches), 2)
        self.assertEqual(updates._active(self.root), self.old)

    def test_revoked_while_staging_never_switches(self):
        self.offer()
        stage = updates._stage

        def revoke(*args):
            result = stage(*args)
            (self.data / "owner.json").write_text('{"owner_id":"owner","owner_ids":[]}')
            return result

        with mock.patch.object(updates, "_stage", side_effect=revoke) as staged:
            self.poll(message(updates.CONFIRM, 2))
            staged.assert_called_once()
        self.assertEqual(updates._active(self.root), self.old)
        self.assertEqual(len(self.sent), 1)

    def test_expiry_cancellation_and_no_offer(self):
        self.poll(message(updates.CONFIRM, 5))
        self.assertEqual(self.sent[-1], updates.RECHECK)
        self.offer()
        p = self.data / "fork-offer.json"
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("credential", p.read_text())
        self.assertNotIn("private", p.read_text())
        value = json.loads(p.read_text())
        p.write_text(json.dumps(dict(value, issued=int(time.time()) - 601)))
        self.poll(message(updates.CONFIRM, 2))
        self.assertEqual(self.sent[-1], updates.RECHECK)
        self.poll(message(updates.CHECK, 3))
        self.poll(message(updates.CANCEL, 4))
        self.assertIn("已取消", self.sent[-1])
        self.poll(message(updates.CONFIRM, 6))
        self.assertEqual(self.sent[-1], updates.RECHECK)
        self.assertEqual(updates._active(self.root), self.old)

    def test_failed_check_delivery_does_not_authorize(self):
        with mock.patch.object(self.client, "cmd_send", return_value=1), \
                contextlib.redirect_stderr(io.StringIO()):
            self.poll(message(updates.CHECK))
        self.poll(message(updates.CONFIRM, 2))
        self.assertEqual(self.sent[-1], updates.RECHECK)
        self.assertEqual(updates._active(self.root), self.old)

    def test_head_moved_since_offer_requires_new_review(self):
        self.offer()
        self.commit("AGENTS.md", "moved")
        self.poll(message(updates.CONFIRM, 2))
        self.assertIn("分支已变化", self.sent[-1])
        self.poll(message(updates.CONFIRM, 3))
        self.assertEqual(self.sent[-1], updates.RECHECK)
        self.assertEqual(updates._active(self.root), self.old)

    def test_rewritten_branch_refused(self):
        self.git("checkout", "--orphan", "unrelated")
        self.commit("AGENTS.md", "non-descendant")
        self.git("branch", "-f", updates.BRANCH, "HEAD")
        self.poll(message(updates.CHECK))
        self.assertIn("拒绝", self.sent[-1])
        self.assertEqual(updates._active(self.root), self.old)

    def test_upgrade_from_legacy_manifest_stages_sync_without_starting_it(self):
        sync = self.root / "current/muse_sync.py"
        sync.unlink()
        with self.assertRaises(updates.UpdateError):
            updates._verify_release(self.root, self.old)
        self.offer()
        self.poll(message(updates.CONFIRM, 2))
        self.assertEqual(updates._active(self.root), self.new)
        self.assertEqual(sync.read_bytes(), (self.source / "muse_sync.py").read_bytes())
        self.assertFalse((self.data / "muse-main").exists())

    def test_bad_script_and_dependency_changes_block_before_switch(self):
        for i, (name, content) in enumerate([("examples/muse-hook/ilink-watch.sh", "if;"),
                                              ("requirements.txt", "extra-package"),
                                              ("ilink.py", "bad python !")]):
            self.git("restore", "--source", self.new, "--", ".")
            self.commit(name, content)
            self.poll(message(updates.CHECK, 10 + 2*i))
            self.poll(message(updates.CONFIRM, 11 + 2*i))
            self.assertEqual(updates._active(self.root), self.old)
            self.assertFalse((self.root / "rollback").is_symlink())

    def test_unhealthy_new_process_restores_old_code(self):
        self.new = self.commit("ilink.py", 'raise SystemExit(2)\n')
        self.offer()
        self.poll(message(updates.CONFIRM, 2))
        self.assertIn("自动回滚", self.sent[-1])
        self.assertEqual(updates._active(self.root), self.old)
        self.assertFalse((self.root / "rollback").is_symlink())

    def test_daily_is_informational_deduplicated_and_opt_in(self):
        updates.daily(self.client)
        self.assertFalse(self.sent)
        self.client._save_version_notify({"subscribed": ["owner", "secondary"]})
        with contextlib.redirect_stdout(io.StringIO()):
            updates.daily(self.client)
            updates.daily(self.client)
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn(updates.CONFIRM, self.sent[0])
        self.assertFalse((self.data / "fork-offer.json").exists())
        self.poll(message(updates.CONFIRM, 4))
        self.assertEqual(self.sent[-1], updates.RECHECK)
        self.assertEqual(updates._active(self.root), self.old)

    def test_busy_worker_and_changed_local_file(self):
        self.offer()
        proc = self.state / "ilink-processing.json"
        proc.write_text('{"msgs":[]}')
        self.poll(message(updates.CONFIRM, 2))
        self.assertIn("正在处理", self.sent[-1])
        proc.unlink()
        self.poll(message(updates.CHECK, 3))
        (self.root / "current/AGENTS.md").write_text("local edit")
        self.poll(message(updates.CONFIRM, 4))
        self.assertIn("本地改动", self.sent[-1])
        self.assertEqual(updates._active(self.root), self.old)

    def test_launcher_recovers_interrupted_switch_before_running(self):
        # Use dry run and a stubbed runtime. Never call a real WeChat API.
        (self.root / "rollback").symlink_to("releases/" + self.old)
        (self.root / "current").unlink()
        (self.root / "current").symlink_to("releases/" + self.new)
        runtime = self.base / "runtime"
        runtime.write_text('echo "$ILINK_CLIENT"; exit 0\n')
        env = dict(os.environ, HATCH_HOOK_RUNTIME=str(runtime), HATCH_HOOK_DRY_RUN="1")
        r = subprocess.run(["bash", str(self.root / "run-hook.sh")], capture_output=True,
                           env=env, timeout=10, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(str(self.root / "current/ilink.py"), r.stdout)
        self.assertEqual(updates._active(self.root), self.old)
        self.assertFalse((self.root / "rollback").is_symlink())


if __name__ == "__main__":
    unittest.main()
