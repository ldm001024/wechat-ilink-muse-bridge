"""Owner-confirmed releases for the Muse hook. No install-by-URL or install-by-SHA CLI.

Bootstrap from a checkout of the pinned branch with:
    python3 bridge_updates.py init /absolute/private/deployment
Installations are immutable directories. Only the 'current' symlink moves.
"""
import contextlib
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

REPO = "https://github.com/ldm001024/wechat-ilink-muse-bridge"
BRANCH = "codex/phase1-wechat-hardening"
REF = "refs/heads/" + BRANCH
TIP = "refs/bridge/candidate"
SHA = re.compile(r"[0-9a-f]{40}")
TTL = 600
CHECK = "检查桥接程序更新"
CONFIRM = "确认更新桥接"
CANCEL = "取消更新桥接"
COMMANDS = {CHECK, "检查桥接更新", CONFIRM, CANCEL}
RUNNER = "examples/muse-hook/run-managed.sh"
FILES = ("ilink.py", "bridge_updates.py", "muse_sync.py", "daemon.py", "requirements.txt", "AGENTS.md",
         "examples/muse-hook/ilink-watch.sh", "examples/muse-hook/ilink-warm-wait.sh", RUNNER)
MANUAL = "部署环境需要人工检查，未切换版本。"
RECHECK = "没有有效的更新确认请求，请先发送「检查桥接程序更新」。"


class UpdateError(Exception):
    """Only fixed local messages go into chat. Never echo git errors or remote prose."""


def _require(condition, message=MANUAL):
    if not condition:
        raise UpdateError(message)


def _run(argv, *, cwd=None, env=None, timeout=10):
    return subprocess.run(argv, cwd=cwd, env=env, timeout=timeout, check=True,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL).stdout


def _git(root, *args, timeout=10):
    # The private bare repo is created here. Do not inherit URL rewrites, helpers,
    # replace refs, alternate object stores, hooks or credentials from the caller.
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
           "GIT_ALLOW_PROTOCOL": "https", "GIT_NO_REPLACE_OBJECTS": "1",
           "GIT_TEMPLATE_DIR": ""}
    return _run(["git", "--git-dir=" + str(root / "objects.git"),
                 "-c", "core.hooksPath=" + os.devnull, "-c", "http.followRedirects=false",
                 "-c", "fetch.fsckObjects=true", *args], cwd=root, env=env, timeout=timeout)


def _fetch(root):
    try:
        _git(root, "fetch", "--no-auto-gc", "--no-tags", "--no-recurse-submodules", REPO + ".git",
             "+" + REF + ":" + TIP, timeout=35)
        sha = _git(root, "rev-parse", "--verify", TIP + "^{commit}").decode().strip()
        _require(SHA.fullmatch(sha))
        return sha
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise UpdateError("无法从指定的 Fork 获取分支，请稍后重新检查。") from exc


def _candidate(root, current):
    target = _fetch(root)
    if target != current:
        try:
            _git(root, "merge-base", "--is-ancestor", current, target)
        except subprocess.CalledProcessError as exc:
            raise UpdateError("目标分支历史已改变，已拒绝降级或跨分支安装。") from exc
    return target


def _blob(root, sha, name):
    # Read only known regular files. No archive extraction, checkout filters or hooks.
    _require(SHA.fullmatch(sha) and name in FILES)
    spec = sha + ":" + name
    row = _git(root, "ls-tree", sha, "--", name).split()
    _require(row[:2] in ([b"100644", b"blob"], [b"100755", b"blob"]))
    _require(0 < int(_git(root, "cat-file", "-s", spec)) <= 2 * 1024 * 1024)
    return _git(root, "cat-file", "blob", spec)


def _stage(root, target, old=None):
    releases = root / "releases"
    final = releases / target
    with tempfile.TemporaryDirectory(dir=releases) as tmp:
        stage = Path(tmp) / "code"
        for name in FILES:
            data = _blob(root, target, name)
            if old and name in ("requirements.txt", RUNNER):
                _require(data == _blob(root, old, name),
                         "依赖或启动器有变化，请在主会话中审查并重新部署。")
            path = stage / name
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o700 if name.endswith(".sh") else 0o600)
            if name.endswith(".py"):
                compile(data, name, "exec")
            elif name.endswith(".sh"):
                _run(["bash", "-n", str(path)])
        if final.exists():
            # A previous trial can be retried only with its original contents.
            _verify_release(root, target)
        else:
            stage.rename(final)
    return final


def _verify_release(root, sha, *, previous=False):
    folder = root / "releases" / sha
    _require(SHA.fullmatch(sha) and folder.resolve() == folder)
    for name in FILES:
        path = folder / name
        # Phase 1.1 staged only its original manifest. Allow that single
        # omission on the outgoing release, never on a new/retried release.
        if previous and name == "muse_sync.py" and not os.path.lexists(path):
            continue
        _require(path.resolve() == path and path.is_file()
                 and path.read_bytes() == _blob(root, sha, name),
                 "运行文件与提交不一致。请先检查本地改动。")


def init(root):
    """One-time setup. Never replace an existing deployment or mix in user state."""
    root = Path(root).expanduser()
    _require(root.is_absolute())
    root = root.resolve()
    for key in ("ILINK_DATA_DIR", "ILINK_HOOK_STATE_DIR"):
        if os.environ.get(key):
            path = Path(os.environ[key]).resolve()
            _require(not path.is_relative_to(root) and not root.is_relative_to(path))
    source = Path(__file__).resolve().parent
    _require(not root.is_relative_to(source))
    local = _run(["git", "rev-parse", "--verify", "HEAD"], cwd=source).decode().strip()
    _require(_run(["git", "symbolic-ref", "HEAD"], cwd=source).decode().strip() == REF,
             "请先检出指定的加固分支。")
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        (root / "releases").mkdir(mode=0o700)
        _git(root, "init", "--bare", "--template=")
        target = _fetch(root)
        _require(local == target, "本地检出版本与远端分支不一致，请先审查最新提交。")
        release = _stage(root, target)
        _require(all((source / name).read_bytes() == (release / name).read_bytes()
                     for name in FILES), "运行文件有本地改动，请先检查。")
        shutil.copy(release / RUNNER, root / "run-hook.sh")
        (root / "current").symlink_to("releases/" + target)
    except BaseException:
        # Only remove the new, private tree created by this invocation.
        shutil.rmtree(root)
        raise
    return target


def _active(root):
    link = os.readlink(root / "current")
    _require(re.fullmatch(r"releases/[0-9a-f]{40}", link))
    return link.split("/")[1]


def _health(root):
    # A new process loads code through the same path used by the next hook tick.
    # Optional stale memory snapshots can warn on a healthy bridge.
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    _run([sys.executable, "-B", "-c",
          "import bridge_updates as u; u._managed_root(); "
          "raise SystemExit(not (callable(u.handle) and callable(u.daily)))"],
         cwd=root / "current", env=env)
    result = subprocess.run([sys.executable, "-B", str(root / "current/ilink.py"),
                             "health", "--offline"], cwd=root, env=env, timeout=15,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL)
    lines = result.stdout.splitlines()
    _require(result.returncode in (0, 1) and lines
             and lines[-1] in (b"verdict: OK", b"verdict: WARNINGS")
             and all(line.startswith(b"WARN: shared-context snapshot")
                     for line in lines if line.startswith(b"WARN:")))


def _switch(root, old, target):
    _require(_active(root) == old)
    saved, current = root / "rollback", root / "current"
    # The stable launcher also consumes this marker after SIGKILL/power loss.
    saved.symlink_to("releases/" + old)
    try:
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            link = Path(tmp) / "next"
            link.symlink_to("releases/" + target)
            os.replace(link, current)
        _health(root)
        saved.unlink()
    except BaseException as exc:
        os.replace(saved, current)
        raise UpdateError("新版启动或自检失败，已自动回滚到 " + old[:12] + "。") from exc


def _primary(client):
    try:
        owner = json.loads(Path(client._owner_path()).read_text()).get("owner_id")
        if isinstance(owner, str) and owner and owner in client.load_owner_ids():
            return owner
    except (OSError, ValueError, AttributeError):
        pass
    return None


def _identity(client, owner):
    _require(owner and owner == _primary(client), "只有当前主账号可以管理桥接更新。")
    session = client.load_session()
    _require(session.get("bot_token"))
    # An offer is invalidated by re-login, even to the same account.
    raw = [owner, session.get("ilink_bot_id"), session["bot_token"]]
    return hashlib.sha256(json.dumps(raw).encode()).hexdigest()


def _summary(root, old, target):
    paths = _git(root, "diff", "--no-ext-diff", "--name-only", "-z", old, target).split(b"\0")
    paths = {p for p in paths if p}
    labels = {"ilink.py": "微信客户端", "bridge_updates.py": "更新程序",
              "daemon.py": "示例守护进程", "AGENTS.md": "Muse 部署说明",
              "muse_sync.py": "主聊天同步", "requirements.txt": "依赖", RUNNER: "启动器"}
    groups = sorted({labels.get(name, "Hook 脚本") for name in FILES if name.encode() in paths})
    details = "、".join(groups) or "仅文档、测试等非运行文件"
    return (f"桥接分支有更新 {old[:12]} → {target[:12]}，共 {len(paths)} 个文件。"
            f"涉及{details}。\n{REPO}/compare/{old}...{target}")


def _read(path):
    if not path.exists():
        return {}
    value = json.loads(path.read_text())
    _require(isinstance(value, dict))
    return value


def _write(client, path, value):
    client._save_json_atomic(str(path), value)


def _managed_root():
    root = Path(os.environ["ILINK_MANAGED_ROOT"]).resolve()
    _require(Path(__file__).resolve().parent == root / "releases" / _active(root))
    return root


def _offer_valid(offer, identity, current, now):
    return (offer.get("delivered") is True and offer.get("identity") == identity
            and offer.get("base") == current
            and isinstance(offer.get("issued"), int) and 0 <= now - offer["issued"] < TTL
            and isinstance(offer.get("target"), str) and SHA.fullmatch(offer["target"]))


@contextlib.contextmanager
def _locked(root):
    with (root / "update.lock").open("a") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise UpdateError("正在检查版本，请稍后再试。") from exc
        yield


def _operate(client, root, owner, command, mid):
    identity = _identity(client, owner)
    old = _active(root)
    path = Path(client.BRIDGE) / "fork-offer.json"
    offer = _read(path)
    if command == CANCEL:
        _write(client, path, {})
        return "已取消桥接更新。"
    if command != CONFIRM:
        _require(command in (CHECK, "检查桥接更新"))
        _write(client, path, {})
        target = _candidate(root, old)
        if target == old:
            return "桥接程序已是指定分支的最新版本 " + old[:12] + "。"
        text = _summary(root, old, target)
        _require(identity == _identity(client, owner))
        _write(client, path, dict(identity=identity, base=old, target=target,
                                  issued=int(time.time()), request=mid))
        return text + "\n请在 10 分钟内单独发送「确认更新桥接」，或发送「取消更新桥接」。"

    _require(_offer_valid(offer, identity, old, int(time.time()))
             and offer.get("request") != mid, RECHECK)
    _write(client, path, {})  # consume before any network or installation work
    target = offer["target"]
    _require(_candidate(root, old) == target and target != old,
             "分支已变化，本次未安装。请重新检查桥接程序更新。")
    _verify_release(root, old, previous=True)
    _stage(root, target, old)
    _require(not (Path(client._hook_state_dir()) / "ilink-processing.json").exists(),
             "Muse 正在处理消息，请稍后重新检查更新。")
    _require(_offer_valid(offer, _identity(client, owner), _active(root), int(time.time())), RECHECK)
    _switch(root, old, target)
    return f"桥接程序已更新到 {target[:12]}，离线自检通过。下一轮 Hook 会使用新版。"


def command_for(message):
    """Only a direct, stand-alone text. Quotes and voice transcriptions are chat."""
    items = message.get("item_list")
    if (message.get("message_type") != 1 or "ref_msg" in message
            or not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict)):
        return None
    item = items[0]
    part = item.get("text_item")
    if (item.get("type") != 1 or "ref_msg" in item or not isinstance(part, dict)
            or "ref_msg" in part):
        return None
    text = part.get("text")
    return text if isinstance(text, str) and text in COMMANDS else None


def handle(client, controls):
    """Called only with original messages from live getupdates, never worker text."""
    if not controls or os.environ.get("HATCH_HOOK_DRY_RUN") == "1":
        return
    owner = _primary(client)
    matches = [(m, action) for m, action in controls if owner and m.get("from_user_id") == owner]
    if not matches:
        return
    msg, command = matches[-1]
    mid, ctx = msg.get("message_id"), msg.get("context_token")
    if (not mid or type(mid) not in (int, str)
            or not isinstance(ctx, str) or not ctx.strip()):
        return
    mid = str(mid)
    # A replay must not repeat an installation or create a new confirmation window.
    key = hashlib.sha256(json.dumps([owner, mid]).encode()).hexdigest()
    receipt = Path(client.BRIDGE) / "fork-reply.json"
    try:
        root = _managed_root()
        with _locked(root):
            last = _read(receipt)
            if last.get("key") == key:
                reply = last["reply"]
            else:
                try:
                    _require(len(matches) == 1, "请分开发送检查和确认指令，等待检查结果后再确认。")
                    reply = _operate(client, root, owner, command, mid)
                except UpdateError as exc:
                    reply = str(exc)
                except Exception:
                    reply = "更新未完成，请在主会话检查部署状态。"
                _write(client, receipt, {"key": key, "reply": reply})
    except UpdateError as exc:
        reply = str(exc)
    except Exception:
        reply = MANUAL
    if owner == _primary(client):
        with contextlib.redirect_stdout(io.StringIO()):
            code = client.cmd_send(owner, ctx, reply, key="fork-" + key)
        if code:
            raise UpdateError("无法发送检查结果。")
        if command in (CHECK, "检查桥接更新"):
            # Never authorize a blind confirmation if the notice failed to send.
            path = Path(client.BRIDGE) / "fork-offer.json"
            offer = _read(path)
            if offer.get("request") == mid and offer.get("identity") == _identity(client, owner):
                _write(client, path, dict(offer, delivered=True))


def daily(client):
    """Once a day, notify a subscribed primary. Never create a confirmation."""
    root = _managed_root()
    owner = _primary(client)
    if not owner:
        return
    identity = _identity(client, owner)
    with _locked(root):
        old = _active(root)
        target = _candidate(root, old)
        path = Path(client.BRIDGE) / "fork-notified.json"
        if (target == old or owner not in client._active_subscribers(client._load_version_notify())
                or _read(path) == {"target": target, "identity": identity}):
            return
        text = _summary(root, old, target) + "\n发送「检查桥接程序更新」查看并申请更新。"
        _require(_identity(client, owner) == identity)
        if client.cmd_proactive(owner, text, key="fork-daily-" + target) == 0:
            _write(client, path, {"target": target, "identity": identity})


if __name__ == "__main__":
    os.umask(0o077)
    if len(sys.argv) != 3 or sys.argv[1] != "init":
        sys.exit("usage: python3 bridge_updates.py init /absolute/new/deployment")
    try:
        print("DEPLOYED:" + init(sys.argv[2]))
    except FileExistsError:
        sys.exit("部署目录已存在，请使用新的空路径，原目录保持不变。")
    except UpdateError as error:
        sys.exit(str(error))
    except Exception as error:
        sys.exit("INIT_FAILED:" + type(error).__name__)
