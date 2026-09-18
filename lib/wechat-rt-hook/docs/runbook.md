# 运维手册

## 1. 启动

```bash
# 0) 一次性：给专用解释器副本授予 CAP_SYS_PTRACE（不改全局 sysctl，不需要常驻 root）
bash tools/install_capability.sh

# 1) 前置：微信已登录并在运行
pgrep -f '/opt/wechat/wechat' | head -1

# 2) 起接收端（attach，不重启微信）
bash start_receiver.sh
```

输出示例：

```
interpreter  : /home/pinky/.local/share/wechat-rt-hook/wxrt-python (cap_sys_ptrace=ep)
wechat pid   : 406
ptrace_scope : 1
--- ~/.local/share/wechat-rt/receiver.log ---
... INFO receiver: sink ready: UnixSocketSink
... INFO receiver: sink ready: WebSocketSink
... INFO receiver.frida_source: attaching to wechat
... INFO receiver: receiver running; press Ctrl+C to stop

receiver pid : 6634
unix socket  : ~/.local/share/wechat-rt/sock
websocket    : ws://127.0.0.1:8765
jsonl        : ~/.local/share/wechat-rt/events.jsonl
```

## 2. 观察

```bash
python3 tools/tail_events.py --jsonl ~/.local/share/wechat-rt/events.jsonl
# 或直接连 socket：
python3 tools/tail_events.py --socket ~/.local/share/wechat-rt/sock
```

输出形如（本地时间 + NEW/DUP + 累计条数）：

```
[14:44:29.975] NEW #1   msgId=1584781880  type=1  48268933807@chatroom <- wxid_uekj1rc09ikt22  @天才小熊猫#54400 怎么没有你
[14:45:37.744] NEW #2   out                              -> wxid_fvgw2q4ttq5j12   OUTD1
```

## 3. 状态与统计

| 目的 | 命令 |
| --- | --- |
| agent 状态（已挂 hook、事件数、重复、错误） | `python3 tools/verify_agent.py --process wechat --rpc-status` |
| 采集后汇总 | `python3 tools/live_report.py ~/.local/share/wechat-rt/events.jsonl` |
| 时延分位 | `python3 tools/latency_report.py ~/.local/share/wechat-rt/events.jsonl` |
| 完整自检 | `bash check.sh` |

`--rpc-status` 的关键字段：

```
"attached": ["addmsg_parser@...","out_bytesize@...","out_serialize@...","sync_db_sink@..."],
"identity": {"ok": true, ...},            # 接收侧类身份
"outgoingIdentity": {"ok": true, ...},    # 发送侧类身份
"ownWxid": "wxid_...",                    # 从接收路径自动学到的本机账号
"emitted": 0, "outEmitted": 0, "duplicates": 0, "errors": 0, "disabled": false
```

## 4. 排障

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `frida is required ...` | 未安装 frida | `pip install "frida>=17,<18"` |
| `unable to access /proc/<pid>/mem: Permission denied` | 解释器没有 `CAP_SYS_PTRACE`，且 `ptrace_scope=1` | 跑 `bash tools/install_capability.sh`，再用 `start_receiver.sh`（它会自动选带能力的解释器）；**不建议**把全局 `ptrace_scope` 改成 0 |
| `install_capability.sh` 报 `setcap` 失败 | 缺 `libcap2-bin`，或文件系统不支持 xattr | `sudo apt-get install -y libcap2-bin`；容器环境若禁用 file caps，只能退回全局 `ptrace_scope=0` |
| 换了 Python 版本后 attach 又失败 | 能力绑定在**文件 inode** 上，重装 python 后副本仍是旧解释器或副本被覆盖 | 重跑 `bash tools/install_capability.sh` |
| `identity-check-failed` | vtable slot[2]/slot[8] 不符 → 版本漂移 | 按 `docs/upgrade.md` 重新定位；**不要**用 `force` 绕过 |
| `prologue-mismatch` | 入口字节与配置不符 → 版本漂移 | 同上 |
| 日志出现 `hook-collision` / `already-instrumented` | 该入口已被另一个 agent/receiver 挂过 | 不会叠加 Hook；先停止并确认旧 receiver 已完全退出，再启动一个实例 |
| 只有接收、没有出向事件 | 本机没发消息，或 agent 未加载出向 hook | 看 `--rpc-status` 的 `attached` 是否含 `out_bytesize`/`out_serialize` |
| 出向事件 `senderId` 为空 | 还没收到过任何消息，本机 wxid 未学到 | 先收一条消息，或在 `config/versions.json` 填 `outgoing.ownWxid` |
| 启动提示 receiver 已运行 | 单实例锁仍被旧 receiver 持有 | 按 PID 文件停止旧进程，确认退出后再启动；不要并行运行两个实例 |
| 微信 CPU 异常 | 极少见 | 用 PID 文件停止唯一 receiver；不要用宽泛 `pkill`，也不要同时启动替代实例 |

## 5. 停止

```bash
kill "$(cat ~/.local/share/wechat-rt/receiver.pid)"
# 等 receiver 完全退出、锁释放后才可再次启动
# 连 CAP_SYS_PTRACE 也想收回：
bash tools/install_capability.sh --uninstall
```

agent 的 hook 会随 receiver 会话一起卸载；微信可继续正常使用。

## 6. 安全须知

- 本工具只**读取**内存并在函数入口插入中断点，不修改微信逻辑、不写入任何数据。
- agent 对每个 hook 点都做序言校验，attach 前若发现字节不符会**拒绝挂载**而不是硬挂。
- 请只在**自己的**账号与自己有权分析的设备上使用。
