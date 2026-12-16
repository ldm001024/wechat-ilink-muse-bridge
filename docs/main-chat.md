# Muse 主聊天实时转发到微信

在已配对的 Linux 设备上运行 `muse_sync.py`，只把主聊天里的新消息发到微信主账号。同步服务只向 Gadget 的本机服务发送一次 `subscribe_chat` 订阅请求，不指定侧聊天 ID。微信侧复用 `ilink.py proactive` 的发送逻辑，不调用 `poll`。原有微信 Hook 和 Muse 工具权限保持不变。

## 启用前确认

- 主聊天中你发的文字、Muse 回复，以及以普通消息形式出现的提醒都会转发。密码、验证码和私人对话也可能被转发到微信，请先核对绑定的主账号。
- 服务收到可读的图片说明、卡片或附件文字时尽量保留，原件需回 Muse 查看。仅有非文字内容时显示提示。系统事件、工具调用、草稿、内部状态和独立侧聊天不在范围内。
- 只接收连接期间的实时事件。微信暂时不可用时，已接收的消息会排队。Gadget 断线时服务会自动重连，断线期间未收到的消息及启动前的聊天记录不会自动补齐。
- 需要一台能持续运行的 Linux 设备、Python 3.10+ 和支持 `subscribe_chat` 的 [官方 Linux Gadget 服务](https://github.com/facebookincubator/muse-gadget-sdk/tree/main/linux)。首次配对按官方指南操作，需要手机 Muse App 和设备配对条件。请使用专用系统账号。设备配对后 Muse 可使用该账号的系统权限。
- 运行同步服务的账号要能访问同一台机器上的 Gadget 套接字和自己的微信桥接数据目录。不要把套接字公开到网络，也不要把令牌贴进聊天。服务不需要单独配置 Muse SDK Token。

如果原 Hook 在 Muse 云端，Linux 设备上看不到它的登录目录，单独更新 GitHub 分支不会建立跨主机连接。可以在配对设备上使用独立的 iLink 机器人扫码绑定同一个微信主账号，专门接收同步消息。若希望使用原机器人，请先确认能在同一受信任环境中访问原登录态，避免重新扫码覆盖正在使用的会话。

## 1. 安装并检查连接

下面的示例使用独立检出目录。已有这个分支的检出目录也可直接使用。命令中的数据路径需要指向实际的私有 iLink 目录。

```bash
umask 077
git clone --single-branch --branch codex/phase1-wechat-hardening \
  https://github.com/ldm001024/wechat-ilink-muse-bridge.git "$HOME/wechat-ilink-mirror"
cd "$HOME/wechat-ilink-mirror"
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
export ILINK_DATA_DIR="$HOME/wechat-ilink-data"
export MUSEGADGET_SOCKET=/run/musegadget/musegadget.sock
```

已有绑定时保留原会话和 `owner.json`。仅在全新、独立的空目录中，按 [扫码和绑定步骤](../AGENTS.md#1-log-in-human-scans-once) 执行 `qrcode`、`login -` 和 `bind`。单独部署同步服务不需要再启动一个微信轮询驱动。

```bash
.venv/bin/python muse_sync.py check
.venv/bin/python muse_sync.py run
```

`check` 检查本地登录态、白名单中的 `owner_id`、已有回复上下文和 Gadget 订阅握手。看到 `MUSE_MAIN_READY` 表示检查通过，检查本身不会给微信发消息。`run` 进入前台运行，看到 `MUSE_MAIN_CONNECTED` 后，在手机或网页的 Muse **主聊天** 发送一条测试消息。微信应依次看到带有「你」和「Muse」标识的两条消息。长回复会编号分段。检查微信原有回复是否正常，再用 Ctrl+C 结束前台进程。

## 2. 配置常驻运行

以下步骤适用于 systemd 用户服务。先核对 [服务模板](../examples/muse-sync/muse-main.service) 的程序、数据目录和套接字路径。模板使用上面示例的默认路径。

```bash
install -Dm600 examples/muse-sync/muse-main.service "$HOME/.config/systemd/user/muse-main.service"
systemctl --user daemon-reload
systemctl --user enable --now muse-main.service
systemctl --user status muse-main.service
.venv/bin/python muse_sync.py status
```

用户服务需要用户管理器持续运行。需要退出登录后继续运行时，请由设备管理员检查该账号的用户服务驻留设置。暂停可用 `systemctl --user stop muse-main.service`，恢复可用 `systemctl --user start muse-main.service`。停机期间不会继续订阅。`status` 仅报告本地待发和重试数量，连接情况查看服务状态和日志。

独立检出的服务应使用同一提交的 `muse_sync.py` 和 `ilink.py`。审查并更新检出目录后重启该服务。托管 Hook 的新部署也会带上同步程序，但不会自动配对或启用转发。从 Phase 1.1 首次升级时，旧安装器不会复制刚增加的同步脚本，请使用上述独立检出目录，或在新路径初始化新版托管部署。不要修改已校验的版本目录。若将服务模板指向托管目录的 `current/muse_sync.py`，更新后需重启服务才能加载新代码。

## 3. 排查和数据保留

| 现象 | 建议 |
|---|---|
| `MUSE_RECONNECT` 或检查失败 | 核实设备已配对并运行支持终端聊天的 Gadget 服务。确认当前系统账号对套接字有访问权。 |
| `NO_ACTIVE_PRIMARY` 或 `NO_WECHAT_CONTEXT` | 核对数据路径、登录状态、主账号和白名单。需要刷新上下文时，给原机器人发一条消息并由原驱动接收。 |
| `QUEUE_ACCOUNT_CHANGED` 或 `PRIMARY_CHANGED` | 旧队列禁止发送到新账号。停止服务，核对原账号与数据路径。不同账号使用独立目录，不要迁移旧队列。 |
| `ALREADY_RUNNING` | 此数据目录已有同步服务。前台进程和常驻服务只保留一个。 |
| `WECHAT_SEND_RETRY` | 检查微信登录态和网络。保留队列，发送会自动退避重试。 |

私有目录 `$ILINK_DATA_DIR/muse-main/` 中的 SQLite 队列含未送达的明文。成功后清除队列正文，保留去重记录约 30 天。已有的 iLink 引用缓存仍可能保存消息。不要把这些文件提交到 Git、粘贴到日志或公开分享。发送成功表示桥接程序拿到微信服务端的发送结果，不代表用户已读。应用按消息 ID 和分段编号去重，不承诺跨系统绝对零重复。

实现依据为官方 SDK 的 [本地服务](https://github.com/facebookincubator/muse-gadget-sdk/blob/702544c3573958886e1d4c8d0c5cbee5ce1d4f0b/linux/src/musegadget/service.py) 与 [终端聊天示例](https://github.com/facebookincubator/muse-gadget-sdk/blob/702544c3573958886e1d4c8d0c5cbee5ce1d4f0b/linux/src/musegadget/terminal_chat.py)。
