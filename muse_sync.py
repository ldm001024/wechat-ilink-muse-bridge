#!/usr/bin/env python3
"""One-way, live Muse main-chat subscription -> private iLink primary account.

Uses the paired Linux Gadget service's local NDJSON socket. No Muse credentials,
history requests, model invocations or WeChat polling. See docs/main-chat.md.
"""
import argparse
import asyncio
from collections import OrderedDict
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time

DEFAULT_SOCKET = "/run/musegadget/musegadget.sock"
MAX_LINE = 2 * 1024 * 1024
MAX_TEXT = 256 * 1024
CHUNK_BYTES = 1600
SEEN_TTL = 30 * 86400
NON_TEXT = "【此消息包含非文字内容，请在 Muse 主聊天查看】"
CONTROLS = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]")
ASSISTANT = {"message.assistant", "delta.message_start", "delta.text_append", "delta.message_done"}


class ConfigurationError(Exception):
    """Local, non-sensitive diagnostic suitable for a service log."""


def digest(*fields):
    return hashlib.sha256(json.dumps(fields, ensure_ascii=True).encode()).hexdigest()


def recipient(client):
    """Never fall back to a secondary account. Keep a queue bound across restarts."""
    try:
        owner = json.loads(Path(client._owner_path()).read_text(encoding="utf-8"))["owner_id"]
        if not isinstance(owner, str) or not owner.strip() or owner not in client.load_owner_ids():
            raise ValueError
        session = client.load_session()
        token = session["bot_token"]
        if not isinstance(token, str) or not token.strip():
            raise ValueError
        bot = session.get("ilink_bot_id")
        scanner = session.get("ilink_user_id")
        if not (bot and scanner):
            # An old session without stable IDs must be re-approved after login.
            return owner, digest("legacy", owner, token)
        return owner, digest("ilink", owner, bot, scanner)
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ConfigurationError("NO_ACTIVE_PRIMARY") from exc


def _visible(content):
    """Read display text and typed text blocks only. Never serialize a raw card."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(part["text"] for part in content if isinstance(part, dict)
                     and part.get("type") == "text" and isinstance(part.get("text"), str))


def _body(payload, mid):
    display = payload.get("display_text")
    if isinstance(display, str) and display.strip():
        return display
    transcript = payload.get("transcript")
    if isinstance(transcript, str) and transcript.strip():
        return transcript
    if isinstance(transcript, dict) and payload.get("role") != "user":
        rows = transcript.get("messages")
        if isinstance(rows, list):
            for row in reversed(rows):
                if (isinstance(row, dict) and row.get("role") == "assistant"
                        and row.get("id") == mid):
                    return _visible(row.get("content"))
    return _visible(payload.get("content")) or _visible(payload.get("text"))


def _has_media(payload):
    if any(payload.get(k) for k in ("attachments", "images", "files", "cards", "resources")):
        return True
    blocks = payload.get("content")
    return isinstance(blocks, list) and any(
        isinstance(b, dict) and b.get("type") in {
            "file", "image", "audio", "video", "attachment", "card", "resource", "link"
        } for b in blocks)


class Messages:
    """Per-connection partials. Row and delta sequence numbers are independent."""

    def __init__(self):
        self.partial = OrderedDict()

    def feed(self, event):
        if not isinstance(event, dict) or event.get("type") != "event":
            return None
        name, p = event.get("event"), event.get("payload")
        if not isinstance(name, str) or not isinstance(p, dict):
            return None
        if name != "message.user" and name not in ASSISTANT:
            return None
        role = "user" if name == "message.user" else "assistant"
        if p.get("role") not in (None, role):
            return None
        # The subscription itself selects main. Its ID can be opaque.
        for source in (event, p):
            if (source.get("is_side_chat") or source.get("chat_type") == "side"
                    or source.get("session_type") == "side" or source.get("is_internal")
                    or source.get("hidden") or source.get("visible") is False):
                return None
        mid = p.get("message_id") or event.get("message_id") or p.get("id")
        if not isinstance(mid, str) or not mid.strip() or len(mid) > 512:
            return None
        if name.startswith("delta."):
            seq = event.get("seq")
            previous, buf = self.partial.get(mid, (None, ""))
            if isinstance(seq, int) and previous is not None and seq <= previous:
                return None
            if name != "delta.message_done":
                delta = p.get("text")
                if name == "delta.text_append" and isinstance(delta, str):
                    buf += delta
                if len(buf) > MAX_TEXT:
                    self.partial.pop(mid, None)
                    raise ValueError("oversized delta")
                self.partial[mid] = (seq if isinstance(seq, int) else previous, buf)
                self.partial.move_to_end(mid)
                if len(self.partial) > 32:
                    self.partial.popitem(last=False)
                return None
        if p.get("display_text_ready") is False:
            return None
        body = _body(p, mid)
        if role == "assistant":
            streamed = self.partial.pop(mid, (None, ""))[1]
            body = body or streamed
        body = CONTROLS.sub("", body).strip()
        if len(body) > MAX_TEXT:
            raise ValueError("oversized message")
        if _has_media(p):
            body = (body + "\n" + NON_TEXT).strip()
        if not body:
            # An empty done event may precede the actual chat row.
            if name == "delta.message_done":
                return None
            body = NON_TEXT
        return role, mid, body, name == "delta.message_done"


def chunks(body):
    """Bound UTF-8 payloads, including the speaker/part header added on send."""
    parts, start, size = [], 0, 0
    for index, char in enumerate(body):
        width = len(char.encode())
        if size + width > CHUNK_BYTES:
            parts.append(body[start:index])
            start, size = index, 0
        size += width
    if start < len(body):
        parts.append(body[start:])
    return parts


class Queue:
    """Persist before sending. Drop plaintext after success and retain dedup keys."""

    def __init__(self, path, binding):
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ConfigurationError("INVALID_QUEUE")
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ConfigurationError("INVALID_QUEUE")
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        self.db = sqlite3.connect(path)
        try:
            self.db.execute("PRAGMA secure_delete=ON")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS account(singleton INTEGER PRIMARY KEY, binding TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS jobs(
                    id INTEGER PRIMARY KEY, msg TEXT NOT NULL, revision TEXT NOT NULL UNIQUE,
                    speaker TEXT NOT NULL, body TEXT, part INTEGER DEFAULT 0,
                    tries INTEGER DEFAULT 0, due REAL NOT NULL, sent REAL,
                    provisional INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS by_msg ON jobs(msg);
                CREATE INDEX IF NOT EXISTS unfinished ON jobs(id) WHERE body IS NOT NULL;
            """)
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO account VALUES (1,?)", (binding,))
                if self.db.execute("SELECT binding FROM account WHERE singleton=1").fetchone() != (binding,):
                    raise ConfigurationError("QUEUE_ACCOUNT_CHANGED")
                self.db.execute("DELETE FROM jobs WHERE sent < ?", (time.time() - SEEN_TTL,))
        except BaseException:
            self.db.close()
            raise
        self.binding = binding
        self.busy = None
        self.next_prune = time.time() + 86400

    def close(self):
        self.db.close()

    def put(self, role, mid, body, provisional=False):
        now = time.time()
        key = digest(self.binding, role, mid)
        revision = digest(key, body)
        with self.db:
            if now >= self.next_prune:
                self.db.execute("DELETE FROM jobs WHERE sent < ?", (now - SEEN_TTL,))
                self.next_prune = now + 86400
            if self.db.execute("SELECT 1 FROM jobs WHERE revision=?", (revision,)).fetchone():
                return
            last = self.db.execute(
                "SELECT id, provisional, part, tries, sent FROM jobs WHERE msg=? ORDER BY id DESC LIMIT 1",
                (key,)).fetchone()
            label = "你" if role == "user" else "Muse"
            if last:
                if provisional or role == "user" or body == NON_TEXT:
                    return
                # Prefer the authoritative row before its streamed preview ships.
                if last[1] and last[0] != self.busy and not any(last[2:]):
                    self.db.execute("UPDATE jobs SET body=?, revision=?, provisional=0, due=? WHERE id=?",
                                    (body, revision, now, last[0]))
                    return
                label += "·更正"
            self.db.execute(
                "INSERT INTO jobs(msg,revision,speaker,body,due,provisional) VALUES(?,?,?,?,?,?)",
                (key, revision, label, body, now + (0.6 if provisional else 0), int(provisional)))

    def first(self):
        return self.db.execute(
            "SELECT id,revision,speaker,body,part,tries,due FROM jobs WHERE body IS NOT NULL "
            "ORDER BY id LIMIT 1").fetchone()

    def counts(self):
        return self.db.execute(
            "SELECT count(*),count(CASE WHEN tries>0 THEN 1 END) FROM jobs WHERE body IS NOT NULL"
        ).fetchone()

    async def deliver(self, send):
        row = self.first()
        if not row:
            return 0.5
        job, revision, label, body, part, tries, due = row
        delay = due - time.time()
        if delay > 0:
            return min(1, delay)
        parts = chunks(body)
        suffix = f" {part+1}/{len(parts)}" if len(parts) > 1 else ""
        text = f"【{label}{suffix}】\n{parts[part]}"
        self.busy = job
        try:
            ok = await asyncio.to_thread(send, text, f"muse-main-{revision}-{part}")
            with self.db:
                if not ok:
                    self.db.execute("UPDATE jobs SET tries=tries+1,due=? WHERE id=?",
                                    (time.time() + min(300, 2 ** min(tries + 1, 9)), job))
                    if tries == 0 or tries % 10 == 0:
                        log("WECHAT_SEND_RETRY")
                elif part + 1 < len(parts):
                    self.db.execute("UPDATE jobs SET part=part+1,tries=0 WHERE id=?", (job,))
                else:
                    self.db.execute("UPDATE jobs SET body=NULL,sent=? WHERE id=?", (time.time(), job))
        finally:
            self.busy = None
        return 0.1


def log(code):
    print(code, file=sys.stderr, flush=True)


def make_sender(client, target):
    def guard(owner, token):
        if (recipient(client) != target or owner != target[0]
                or client.load_session().get("bot_token") != token):
            raise ConfigurationError("PRIMARY_CHANGED")

    def send(text, key):
        if recipient(client) != target:
            raise ConfigurationError("PRIMARY_CHANGED")
        # The CLI's stdout can contain diagnostics. The service emits only
        # fixed status codes on stderr, never diagnostics or the message.
        with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink):
            result = client.cmd_proactive(target[0], text, key=key, before_send=guard)
        return result == 0

    return send


async def record(reader):
    data = await reader.readline()
    if not data:
        raise ConnectionError("socket closed")
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("invalid record")
    return value


@contextlib.asynccontextmanager
async def subscription(path):
    if not hasattr(asyncio, "open_unix_connection"):
        raise ConfigurationError("LINUX_GADGET_SERVICE_REQUIRED")
    reader, writer = await asyncio.wait_for(
        asyncio.open_unix_connection(str(path), limit=MAX_LINE), 10)
    try:
        # No session_id: only the default main chat, no send operation.
        writer.write(b'{"op":"subscribe_chat"}\n')
        await writer.drain()
        ready = await asyncio.wait_for(record(reader), 90)
        if ready.get("type") != "ready":
            raise ConnectionError("subscription unavailable")
        yield reader
    finally:
        writer.close()
        with contextlib.suppress(OSError, asyncio.TimeoutError):
            await asyncio.wait_for(writer.wait_closed(), 2)


async def consume(reader, queue, validate):
    messages = Messages()
    while True:
        value = await record(reader)
        if value.get("type") != "chat_event":
            raise ConnectionError("subscription ended")
        try:
            item = messages.feed(value.get("event"))
        except ValueError:
            log("MESSAGE_TOO_LARGE")
            continue
        if item:
            validate()
            queue.put(*item)


async def listen(path, queue, validate):
    failures = 0
    while True:
        started = time.monotonic()
        try:
            async with subscription(path) as reader:
                validate()
                log("MUSE_MAIN_CONNECTED")
                await consume(reader, queue, validate)
        except (OSError, ValueError, asyncio.TimeoutError, RecursionError) as exc:
            if time.monotonic() - started >= 60:
                failures = 0
            log("MUSE_RECONNECT " + type(exc).__name__)
            await asyncio.sleep(min(60, 2 ** min(failures, 6)))
            failures += 1


async def serve(path, queue, client, target):
    def validate():
        if recipient(client) != target:
            raise ConfigurationError("PRIMARY_CHANGED")

    async def deliver():
        send = make_sender(client, target)
        while True:
            await asyncio.sleep(await queue.deliver(send))

    tasks = [asyncio.create_task(listen(path, queue, validate)), asyncio.create_task(deliver())]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@contextlib.contextmanager
def lease(directory):
    if sys.platform != "linux":
        raise ConfigurationError("LINUX_GADGET_SERVICE_REQUIRED")
    import fcntl
    fd = os.open(directory / "run.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ConfigurationError("ALREADY_RUNNING") from exc
        yield
    finally:
        os.close(fd)


async def main(command):
    root = Path(os.environ.get("ILINK_DATA_DIR", ""))
    if not root.is_absolute() or not root.is_dir():
        raise ConfigurationError("SET_ABSOLUTE_ILINK_DATA_DIR")
    import ilink
    target = recipient(ilink)
    socket = Path(os.environ.get("MUSEGADGET_SOCKET") or DEFAULT_SOCKET)
    directory = root / "muse-main"
    if directory.is_symlink():
        raise ConfigurationError("INVALID_STATE_DIRECTORY")
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)
    with contextlib.closing(Queue(directory / "delivery.sqlite3", target[1])) as queue:
        if command == "status":
            pending, retrying = queue.counts()
            print(f"MUSE_MAIN_QUEUE pending={pending} retrying={retrying}")
            return
        if command == "check":
            if not (ilink.load_contacts().get(target[0]) or {}).get("context_token"):
                raise ConfigurationError("NO_WECHAT_CONTEXT")
            async with subscription(socket):
                print("MUSE_MAIN_READY")
            return
        with lease(directory):
            await serve(socket, queue, ilink, target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["check", "run", "status"])
    args = parser.parse_args()
    os.umask(0o077)
    try:
        asyncio.run(main(args.command))
    except KeyboardInterrupt:
        pass
    except ConfigurationError as error:
        sys.exit(str(error))
    except Exception as error:
        sys.exit("MUSE_MAIN_FAILED " + type(error).__name__)
