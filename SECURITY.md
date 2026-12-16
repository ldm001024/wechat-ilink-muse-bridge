# Security Policy

## Deployment boundaries

Use a reviewed commit of this fork. Upstream release reminders are informational.
The managed Muse launcher trusts write access to the pinned fork branch.
A confirmed release runs with the service account's privileges. Restrict
branch writers and review the commit comparison before confirming. Git
object checks verify content and ancestry, without authenticating a
particular author. Protect the private deployment directory and its bare
Git store. Keep local changes outside the generated release directories.

A direct check from the primary owner yields a ten-minute offer bound to
the login and both commit IDs. Installation requires a subsequent direct
confirmation, the same remote tip and an allowlisted primary owner.
Daily notices, other senders, the legacy updater and quotes cannot install.
The stable launcher restores interrupted switches on the next invocation.
Automatic recovery covers activation and offline startup checks. It cannot
undo side effects from installed code or detect a later service outage.
Review dependency or launcher changes manually and initialize a new deployment.
Keep the client, hook and deployment instructions on the same revision.
The bridge verifies owner binding, checks the current allowlist for inbound
and outbound traffic, and limits attachment reads to private outbox files.
It preserves Muse's tool permissions. Other tools may still read, modify
and transmit data. Only approve accounts you personally control.

Use private, separate data and hook state directories for each account.
New private state files use mode `0600` on POSIX. Review permissions on
pre-existing data. Local queues, quote caches, media and optional model
history may contain plaintext even when operational logs omit chat text.
Keep `poll` and pairing output private. For the hook, use `read-batch`
after claiming a batch and `@cached` when replying.

## Reporting a vulnerability

**Do not open a public issue for a security vulnerability.**

Use GitHub's private vulnerability reporting instead: go to the
repository's **Security** tab → **Report a vulnerability**. Include
what the problem is, how to reproduce it, and what an attacker could
gain. You should get a reply within a few days.

## The one rule that matters most here

The bridge's data directory (`ILINK_DATA_DIR`, default `./data/`)
contains `session.json` with the bot's **login token — a credential**.
Anyone holding it can operate the bot session.

- Never commit the data directory, a session file, a QR login image,
  or unredacted chat logs to git, an issue, or a pull request.
- When reporting bugs, strip tokens, session contents and user IDs
  from logs before pasting them anywhere.
- If you accidentally published a token, treat it as compromised:
  log the bot in again (fresh QR scan) as soon as possible and remove
  the leaked copy, including from git history where feasible.

---

# 安全政策（中文摘要）

- 发现安全漏洞**不要公开提 issue**，请走仓库 Security 标签页的
  私密漏洞报告通道。
- 数据目录里的 `session.json` 是登录凭证：绝不要把数据目录、
  session 文件、登录二维码、未打码的聊天记录提交到仓库或贴到
  issue/PR 里。token 一旦泄露，立刻重新扫码登录并清理泄露副本。
