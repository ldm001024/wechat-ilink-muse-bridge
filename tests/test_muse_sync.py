"""Live main-chat mirror. No external service or credential is needed."""
import asyncio
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import muse_sync as sync


def event(name, mid="1", seq=1, **values):
    return {"type": "event", "event": name, "seq": seq,
            "payload": {"message_id": mid, **values}}


def wire(*events):
    records = [{"type": "ready"}]
    records.extend({"type": "chat_event", "event": e} for e in events)
    return b"".join(json.dumps(r, ensure_ascii=False).encode() + b"\n" for r in records)


def connection(data):
    reader = asyncio.StreamReader(limit=sync.MAX_LINE)
    reader.feed_data(data)
    reader.feed_eof()
    writer = mock.Mock()
    writer.drain = mock.AsyncMock()
    writer.wait_closed = mock.AsyncMock()
    return reader, writer


class Normalization(unittest.TestCase):
    def setUp(self):
        self.feed = sync.Messages().feed

    def test_both_roles_and_display_text(self):
        user = event("message.user", display_text="手机消息", content="technical data")
        self.assertEqual(self.feed(user), ("user", "1", "手机消息", False))
        result = self.feed(event("message.assistant", "r", display_text="🕐 提醒\n会议"))
        self.assertEqual(result, ("assistant", "r", "🕐 提醒\n会议", False))

    def test_stream_interleaves_and_uses_separate_sequence_space(self):
        self.assertIsNone(self.feed(event("delta.message_start", seq=1)))
        self.assertIsNone(self.feed(event("delta.text_append", seq=2, text="A")))
        self.assertIsNone(self.feed(event("delta.text_append", seq=2, text="A")))
        self.feed(event("message.user", "phone", seq=999, text="question"))
        self.feed(event("delta.text_append", "other", seq=3, text="B"))
        self.feed(event("delta.text_append", seq=4, text="C"))
        self.assertEqual(self.feed(event("delta.message_done", seq=5))[2:], ("AC", True))
        self.assertEqual(self.feed(event("delta.message_done", "other", seq=6))[2], "B")

    def test_final_replaces_stream_and_filters_controls(self):
        self.feed(event("delta.text_append", text="draft"))
        result = self.feed(event("delta.message_done", seq=2, display_text="final\x00\ud800"))
        self.assertEqual(result[2], "final")
        self.assertIsNone(self.feed(event("message.user", display_text_ready=False, text="private")))

    def test_structured_transcript_only_exposes_matching_assistant(self):
        rows = [{"id": "1", "role": "assistant",
                 "content": [{"type": "tool_call", "text": "secret"},
                             {"type": "text", "text": "visible"}]},
                {"id": "2", "role": "assistant", "content": "another"},
                {"id": "1", "role": "system", "content": "private"}]
        result = self.feed(event("message.assistant", transcript={"messages": rows}))
        self.assertEqual(result[2], "visible")

    def test_nontext_has_placeholder_no_raw_resource_url(self):
        result = self.feed(event("message.user", content=[
            {"type": "text", "text": "caption"}, {"type": "image", "url": "private_url"}]))
        self.assertEqual(result[2], "caption\n" + sync.NON_TEXT)
        result = self.feed(event("message.assistant", cards=[{"token": "private"}]))
        self.assertEqual(result[2], sync.NON_TEXT)
        self.assertIsNone(self.feed(event("delta.message_done")))

    def test_ignore_non_message_roles_private_events_and_wrong_chat(self):
        for e in [None, {}, {"type": "event", "event": {}, "payload": {}},
                  event("heartbeat"), event("agent.status"), event("tool.result"),
                  event("message.user", hidden=True), event("message.user", is_side_chat=True),
                  event("message.assistant", role="tool"), event("message.user", mid=""),
                  event("message.user", chat_type="side"), event("message.assistant", is_internal=True),
                  event("message.assistant", role="user"), event("message.system")]:
            self.assertIsNone(self.feed(e))

    def test_utf8_boundaries(self):
        body = "中🙂\n" * 2000
        parts = sync.chunks(body)
        self.assertGreater(len(parts), 2)
        self.assertEqual("".join(parts), body)
        self.assertTrue(all(0 < len(x.encode()) <= sync.CHUNK_BYTES for x in parts))


class Delivery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "data"
        env = mock.patch.dict(os.environ, ILINK_DATA_DIR=str(self.data),
                              ILINK_HOOK_STATE_DIR=str(self.root / "hook"))
        env.start()
        self.addCleanup(env.stop)
        spec = importlib.util.spec_from_file_location("sync_client", ROOT / "ilink.py")
        c = self.client = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(c)
        c.save_owner("owner")
        c.save_session({"ilink_user_id": "scanner", "ilink_bot_id": "bot", "bot_token": "secret"})
        c.save_contacts({"owner": {"context_token": "ctx"}})
        self.target = sync.recipient(c)
        self.path = self.root / "queue.sqlite3"
        self.queue = sync.Queue(self.path, self.target[1])
        self.addCleanup(lambda: self.queue.close())
        self.api = c.api = mock.Mock(return_value={"code": 0, "message_id": "wx-1"})
        self.send = sync.make_sender(c, self.target)

    async def test_socket_and_wechat_end_to_end(self):
        delivery = wire(event("message.user", "p", display_text="phone"),
                        event("delta.text_append", "a", seq=2, text="part"),
                        event("delta.message_done", "a", seq=3, content="answer"),
                        event("message.assistant", "a", display_text="answer"),
                        event("message.assistant", "task", display_text="Reminder"))
        reader, writer = connection(delivery)
        with mock.patch.object(asyncio, "open_unix_connection",
                               mock.AsyncMock(return_value=(reader, writer)), create=True):
            with self.assertRaises(ConnectionError):
                async with sync.subscription("/private/gadget.sock") as source:
                    await sync.consume(source, self.queue, lambda: None)
        writer.write.assert_called_once_with(b'{"op":"subscribe_chat"}\n')
        writer.close.assert_called_once()
        self.assertEqual(self.queue.counts(), (3, 0))
        with mock.patch.object(sync.time, "time", return_value=2000000000):
            for _ in range(3):
                await self.queue.deliver(self.send)
        self.assertEqual(self.queue.counts(), (0, 0))
        messages = []
        for call in self.api.call_args_list:
            self.assertEqual(call.args[1], "ilink/bot/sendmessage")
            msg = call.args[2]["msg"]
            self.assertEqual(msg["to_user_id"], "owner")
            messages.append(msg["item_list"][0]["text_item"]["text"])
        self.assertEqual(messages, ["【你】\nphone", "【Muse】\nanswer", "【Muse】\nReminder"])

    async def test_live_subscription_keeps_reading_while_wechat_is_slow(self):
        # Exercise both loops with a local stream, including on non-Linux CI.
        app, peer = socket.socketpair()
        self.addCleanup(app.close)
        reader, writer = await asyncio.open_connection(sock=peer)
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        async def connect(path, limit):
            return await asyncio.open_connection(sock=app, limit=limit)

        def slow_api(method, path, body, **kwargs):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(8):
                raise TimeoutError
            return {"code": 0, "message_id": str(self.api.call_count)}

        async def wait_for_count(n):
            while self.queue.counts()[0] != n:
                await asyncio.sleep(0.01)

        self.api.side_effect = slow_api
        with mock.patch.object(asyncio, "open_unix_connection", connect, create=True):
            task = asyncio.create_task(sync.serve("socket", self.queue, self.client, self.target))
            try:
                request = await asyncio.wait_for(reader.readline(), 4)
                self.assertEqual(json.loads(request), {"op": "subscribe_chat"})
                writer.write(wire(event("message.user", text="first")))
                await writer.drain()
                await asyncio.wait_for(started.wait(), 4)
                row = wire(event("message.assistant", "r", text="后续消息")).split(b"\n", 1)[1]
                writer.write(row[:12])
                await writer.drain()
                writer.write(row[12:])
                await writer.drain()
                await asyncio.wait_for(wait_for_count(2), 4)
                self.api.assert_called_once()
                release.set()
                await asyncio.wait_for(wait_for_count(0), 4)
                texts = [c.args[2]["msg"]["item_list"][0]["text_item"]["text"]
                         for c in self.api.call_args_list]
                self.assertEqual(texts, ["【你】\nfirst", "【Muse】\n后续消息"])
            finally:
                release.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                writer.close()
                await writer.wait_closed()

    async def test_unavailable_service_and_bad_ready_close_without_sending(self):
        reader, writer = connection(b'{"type":"error","message":"private"}\n')
        with mock.patch.object(asyncio, "open_unix_connection",
                               mock.AsyncMock(return_value=(reader, writer)), create=True):
            with self.assertRaises(ConnectionError):
                async with sync.subscription("fake"):
                    self.fail("not ready")
        writer.close.assert_called_once()
        self.api.assert_not_called()

    async def test_reconnect_and_replay(self):
        first = connection(wire(event("message.user", text="one")))
        second = connection(wire(event("message.user", text="one"),
                                 event("message.assistant", "2", text="two")))
        opened = mock.AsyncMock(side_effect=[first, second, asyncio.CancelledError()])
        delay = mock.AsyncMock()
        with mock.patch.object(asyncio, "open_unix_connection", opened, create=True), \
                mock.patch.object(asyncio, "sleep", delay), contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(asyncio.CancelledError):
                await sync.listen("socket", self.queue, lambda: None)
        self.assertEqual(self.queue.counts(), (2, 0))
        self.assertEqual(delay.await_count, 2)
        self.assertNotIn("one", err.getvalue())
        self.assertNotIn("two", err.getvalue())

    async def test_final_row_correction_and_redelivery(self):
        q = self.queue
        q.put("assistant", "r", "preview", True)
        q.put("assistant", "r", "authoritative")
        q.put("assistant", "r", "preview", True)
        await q.deliver(self.send)
        q.put("assistant", "r", "authoritative")
        q.put("assistant", "r", "edited")
        await q.deliver(self.send)
        self.assertEqual(q.counts(), (0, 0))
        texts = [call.args[2]["msg"]["item_list"][0]["text_item"]["text"]
                 for call in self.api.call_args_list]
        self.assertEqual(texts, ["【Muse】\nauthoritative", "【Muse·更正】\nedited"])

    async def test_identical_text_different_ids_restart_and_scrubbing(self):
        self.queue.put("user", "u", "private-text")
        self.queue.put("user", "v", "private-text")
        await self.queue.deliver(self.send)
        self.queue.close()
        self.queue = sync.Queue(self.path, self.target[1])
        self.queue.put("user", "u", "private-text")
        self.assertEqual(self.queue.counts(), (1, 0))
        await self.queue.deliver(self.send)
        self.assertEqual(self.queue.db.execute("SELECT count(body) FROM jobs").fetchone()[0], 0)
        self.assertNotIn(b"private-text", self.path.read_bytes())
        self.assertNotIn("private-text", Path(self.client.SEND_AUDIT_FILE).read_text())
        self.assertEqual(self.api.call_count, 2)

    async def test_keyed_retry_and_chunk_resume(self):
        attempts = []

        def flaky(text, key):
            attempts.append((text, key))
            return len(attempts) != 2

        self.queue.put("assistant", "x", "a" * (sync.CHUNK_BYTES + 2))
        await self.queue.deliver(flaky)
        with contextlib.redirect_stderr(io.StringIO()):
            await self.queue.deliver(flaky)
        self.assertEqual(self.queue.counts(), (1, 1))
        self.queue.close()
        self.queue = sync.Queue(self.path, self.target[1])
        with mock.patch.object(sync.time, "time", return_value=2000000000):
            await self.queue.deliver(flaky)
        self.assertEqual(self.queue.counts(), (0, 0))
        self.assertEqual(attempts[1], attempts[2])
        self.assertNotEqual(attempts[0][1], attempts[2][1])
        self.assertIn("2/2", attempts[2][0])

    async def test_crash_after_api_success_reuses_bridge_ledger(self):
        self.queue.put("user", "u", "test")
        key = "muse-main-" + self.queue.first()[1] + "-0"
        self.assertTrue(self.send("【你】\ntest", key))
        await self.queue.deliver(self.send)
        self.api.assert_called_once()
        self.assertEqual(self.queue.counts(), (0, 0))

    async def test_owner_replacement_does_not_redirect_queue(self):
        self.queue.put("user", "u", "private")
        (self.data / "owner.json").write_text(
            '{"owner_id":"other","owner_ids":["owner","other"]}')
        with self.assertRaises(sync.ConfigurationError):
            await self.queue.deliver(self.send)
        self.api.assert_not_called()
        with self.assertRaisesRegex(sync.ConfigurationError, "QUEUE_ACCOUNT_CHANGED"):
            sync.Queue(self.path, sync.recipient(self.client)[1])
        self.assertEqual(self.queue.counts(), (1, 0))

    async def test_revoked_between_attempts_fails_closed(self):
        def change(*args, **kwargs):
            self.client.save_owner("new")
            return {"code": 1}

        self.api.side_effect = change
        self.queue.put("user", "u", "private")
        with self.assertRaises(sync.ConfigurationError):
            await self.queue.deliver(self.send)
        self.api.assert_called_once()
        self.assertEqual(self.queue.counts(), (1, 0))

    async def test_session_and_owner_fail_closed(self):
        self.client.save_session({"ilink_user_id": "scanner", "ilink_bot_id": "different",
                                  "bot_token": "new"})
        with self.assertRaises(sync.ConfigurationError):
            self.send("private", "key")
        (self.data / "owner.json").write_text('{"owner_id":"owner","owner_ids":[]}')
        with self.assertRaises(sync.ConfigurationError):
            sync.recipient(self.client)
        self.api.assert_not_called()

    async def test_check_does_not_send_or_poll(self):
        reader, writer = connection(wire())
        with mock.patch.dict(sys.modules, ilink=self.client), \
                mock.patch.object(asyncio, "open_unix_connection",
                                  mock.AsyncMock(return_value=(reader, writer)), create=True), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            await sync.main("check")
            await sync.main("status")
        self.assertIn("MUSE_MAIN_READY", out.getvalue())
        self.assertIn("pending=0", out.getvalue())
        self.api.assert_not_called()
        writer.write.assert_called_once_with(b'{"op":"subscribe_chat"}\n')

    @unittest.skipUnless(sys.platform == "linux", "Linux Unix sockets and flock")
    async def test_real_service_socket_and_exclusive_lease(self):
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        with sync.lease(self.root):
            with self.assertRaises(sync.ConfigurationError):
                with sync.lease(self.root):
                    self.fail("second listener")
        requests = []

        async def server(reader, writer):
            requests.append(await reader.readline())
            writer.write(wire(event("message.user", text="hello")))
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        path = self.root / "g.sock"
        srv = await asyncio.start_unix_server(server, path=str(path))
        async with srv:
            with self.assertRaises(ConnectionError):
                async with sync.subscription(path) as reader:
                    await sync.consume(reader, self.queue, lambda: None)
        self.assertEqual(requests, [b'{"op":"subscribe_chat"}\n'])
        self.assertEqual(self.queue.counts(), (1, 0))


if __name__ == "__main__":
    unittest.main()
