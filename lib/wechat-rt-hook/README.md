# wechat-rt-hook · 实时微信消息读取

在 **Linux 微信 4.1.13.9** 上，把**收到**和**自己发出**的消息，在客户端内部处理完成的同一瞬间
变成一条 JSON 事件，通过 Unix Socket / WebSocket / JSONL 实时吐出。**不轮询数据库**。

- 收到的消息 → Hook `micromsg::AddMsg::MergePartialFromCodedStream`
- 自己发出的消息 → Hook `micromsg::MicroMsgRequestNew::ByteSizeLong / SerializeWithCachedSizes`
- 两个方向共用同一套事件 schema，出向事件带 `direction:"out"` / `source:"out_msg_req"`

## 0. 环境要求

| 项 | 要求 |
| --- | --- |
| 系统 | Linux（含 WSL2 Ubuntu-24.04） |
| 微信 | 官方 `wechat-stable 4.1.13.9 amd64`（`.deb` 安装，`/opt/wechat/wechat`） |
| Python | 3.10+ |
| Frida | 17.x（`pip install "frida>=17,<18"`） |

**权限：不需要改任何全局内核参数，也不需要 root 常驻。**
附加到一个不是自己启动的进程，需要 `CAP_SYS_PTRACE`。本工具的做法是把它**只授予一个专用解释器副本**：

```bash
bash tools/install_capability.sh      # 一次性；之后不用 sudo、不用改 sysctl
```

它复制一份 python 到 `~/.local/share/wechat-rt-hook/wxrt-python` 并 `setcap cap_sys_ptrace+ep`：
接收端仍以普通用户运行，`/proc/sys/kernel/yama/ptrace_scope` **保持系统默认值 1**，
只有这一个解释器（及其子进程）能调试其它进程。卸载：`bash tools/install_capability.sh --uninstall`。

> 对照（本机实测，`ptrace_scope=1`）：普通 `python3` attach → `Permission denied`；
> 带 capability 的副本 attach → 成功。输出见 `docs/runbook.md` 的排障表。
>
> 只有在文件能力不可用的环境（无 `setcap`、容器禁用 file caps）才退回到
> `echo 0 | sudo tee /proc/sys/kernel/yama/ptrace_scope`；这是**不建议**的全局降级。

## 1. 三步跑起来

```bash
# ① 一次性：给专用解释器副本授予 CAP_SYS_PTRACE（之后不再需要 sudo / 不改 sysctl）
bash tools/install_capability.sh

# ② 确认微信已登录并在运行（不需要重启它）
pgrep -f '/opt/wechat/wechat' | head -1

# ③ 起接收端：attach 到微信进程，同时输出 UDS + WebSocket + JSONL
bash start_receiver.sh

# ④ 另开一个终端实时观察
python3 tools/tail_events.py --jsonl /tmp/wechat-rt/events.jsonl
```

`start_receiver.sh` 默认参数可以用环境变量覆盖：

```bash
SOCKET=/tmp/wechat-rt.sock WS_PORT=8765 JSONL=/tmp/wechat-rt/events.jsonl bash start_receiver.sh
```

用手机或另一台设备发一条消息、再在本机微信里发一条消息，观察器上应该各出现一行。

## 2. 输出事件格式（`wechat-rt.event/v1`）

三种出口（UDS / WebSocket / JSONL）发的是**同一个对象**，键固定 14 个，未知键进 `extra`：

| 键 | 类型 | 说明 |
| --- | --- | --- |
| `schema` | str | 恒为 `wechat-rt.event/v1` |
| `event` | str | 恒为 `message`（其他类型不进 pipeline） |
| `msgId` | str | 消息 id（uint32），出向消息为空串 |
| `msgType` | int | 1 文本、3 图片、47 表情、49 appmsg/XML、51 oplog、10002 系统通知 |
| `roomId` | str \| null | 群 id（`...@chatroom`）；私聊为 `null` |
| `senderId` | str | 发送者 wxid；出向消息为本机 wxid（自动识别） |
| `content` | str \| null | 正文；群聊里 `<sender>:\n` 前缀已剥离 |
| `timestamp` | int | epoch 秒 |
| `timestampSource` | str | `msg_ctime`（接收，服务端时间）/ `out_req_ctime`（出向，客户端时间）/ `recv_time`（兜底） |
| `isGroup` | bool | 群聊 |
| `recvTimeMs` | int | 本机收到该事件的时刻（毫秒） |
| `source` | str | `addmsg_parse`（接收）/ `out_msg_req`（出向） |
| `seq` | int | agent 内自增序号，可用来判断是否丢事件 |
| `extra` | dict | `direction`、`clientMsgId`、`toUser`、`newMsgId`、`pid`、`tid`、`version` 等 |

**收到的群消息**

```json
{"schema":"wechat-rt.event/v1","event":"message","msgId":"1584781880","msgType":1,
 "roomId":"48268933807@chatroom","senderId":"wxid_uekj1rc09ikt22",
 "content":"@天才小熊猫#54400 怎么没有你","timestamp":1789109069,
 "timestampSource":"msg_ctime","isGroup":true,"recvTimeMs":1789109069975,
 "source":"addmsg_parse","seq":1,
 "extra":{"toUser":"wxid_me","newMsgId":"632637577067802616","pid":406,"tid":426}}
```

**自己发出的消息**

```json
{"schema":"wechat-rt.event/v1","event":"message","msgId":"","msgType":1,"roomId":null,
 "senderId":"wxid_me","content":"hello","timestamp":1789109137,
 "timestampSource":"out_req_ctime","isGroup":false,"recvTimeMs":1789109137744,
 "source":"out_msg_req","seq":11,
 "extra":{"direction":"out","toUser":"wxid_friend","clientMsgId":"4118636675"}}
```

**延迟怎么读**：接收侧直接算 `recvTimeMs/1000 - timestamp`；出向的 `timestamp` 是客户端
`CreateTime`（只有**秒级**精度），该差值天然落在 0~1000 ms，**不能**当端到端时延。

## 3. 三种出口

| 出口 | 参数 | 用法 |
| --- | --- | --- |
| Unix Socket（默认） | `--socket /tmp/wechat-rt.sock` | 行分隔 JSON；`socat - UNIX-CONNECT:/tmp/wechat-rt.sock` |
| WebSocket | `--ws-port 8765` | `ws://127.0.0.1:8765`，最小 RFC6455 实现，无需第三方库 |
| JSONL 文件 | `--jsonl <path>` | 追加写，便于事后统计 |

三种可同时开。接收端是**纯标准库**实现（只有 `frida` 一个外部依赖，且是惰性导入）。

## 4. 自检

```bash
bash check.sh          # 完整自检（不需要登录账号也可跑大部分）
```

单项检查：

```bash
python3 tools/verify_agent.py --process wechat --rpc-status --expect-identity   # 真实进程上门控校验
python3 tools/mock_agent.py --verify                                          # 离线跑通 pipeline（不需要微信）
python3 tools/e2e_synthetic_out.py                                            # 出向字段/去重/守卫（需要微信进程在跑）
```

期望：`OK: hooked [...]`、`identity.ok: true`、`outgoingIdentity.ok: true`、
`VERIFY OK`、`OUTGOING SYNTHETIC E2E OK`。

## 5. 配置

所有版本相关数字（RVA、序言字节、字段偏移）**只**在 `config/versions.json`，代码里没有硬编码。

| 位置 | 含义 |
| --- | --- |
| `versions["4.1.13.9"].addmsg` | 接收侧 hook 点、vtable、序言、字段偏移表 |
| `versions["4.1.13.9"].outgoing` | 发送侧 hook 点、vtable、序言、字段偏移表 |
| `versions["4.1.13.9"].outgoing.ownWxid` | 本机 wxid 的**兜底值**；正常会自动从接收路径识别，留空即可 |
| `agent.errorBudget` | 连续错误达到该值自动停用 hook（保护微信） |
| `agent.dedupTtlMs` / `maxDedupEntries` | 去重窗口与容量 |

安全设计：agent 在 attach 前做**序言字节校验**，并做 **vtable 类身份校验**；
出向回调还对每个对象再校验一次 vtable。任何一项不符就拒绝 attach 并报 `identity-check-failed`，
不会带着错误的地址去 hook（这是避免微信崩溃的关键）。

## 6. 已知边界（请如实告知下游）

- **只支持 4.1.13.9**；微信升级后 RVA/序言会漂移，agent 会拒绝 attach（不会崩），
  按 `docs/upgrade.md` 重新定位。
- 接收延迟的 **p50 ≈ 1.3 s** 是"发送方 → 腾讯服务器 → 长连接推送"的固有耗时，客户端侧换任何
  Hook 点都压不下来（微信自己消费该消息与我们 hook 是**同一毫秒**）。别对外宣称亚秒级。
- 出向消息**没有服务端 id**，`msgId` 为空，去重键是 `(timestamp, clientMsgId)`。
- 出向非文本类型（图片/表情/文件/语音）的 `content` 形态、出向小时级稳定性**未验证**。
- 不做：发消息、登录协议、心跳、MMTLS 解密、完整 API。
- 微信重启后需要重新运行 `start_receiver.sh`（agent 不自动重连）。

## 7. 目录结构

```
wechat-rt-hook/
├── start_receiver.sh          起接收端（一步）
├── check.sh                   自检
├── VERSION
├── agent/wechat_rt_agent.js   Frida agent（接收 + 发送两套 hook、字段解码、去重）
├── config/versions.json       所有版本相关数字
├── receiver/                  纯标准库接收端（frida_source/pipeline/schema/dedup/sinks）
├── tools/
│   ├── install_capability.sh  授予专用解释器 CAP_SYS_PTRACE（替代全局 ptrace_scope=0）
│   ├── verify_agent.py        门控校验（序言 + 类身份 + rpc status）
│   ├── mock_agent.py          离线 pipeline 演示与校验
│   ├── tail_events.py         实时观察器（NEW/DUP + 本地时间戳）
│   ├── live_report.py         事件统计（条数/群私/类型直方图/去重）
│   ├── latency_report.py      时延分位
│   ├── e2e_synthetic_out.py   出向合成真机验证
│   ├── wx_analyze.py          静态分析底层库（升级重新定位时用）
│   ├── functions.py           .eh_frame_hdr 精确函数入口表（避免 hook 非入口地址）
│   └── locate/                版本升级时的定位工具（见 docs/upgrade.md）
└── docs/
    ├── runbook.md             运维手册（启动/观察/排障）
    ├── protocol.md            UDS / WebSocket 线格式
    └── upgrade.md             微信升级后如何重新定位
```

## 7. 安全与最小化（明确说明）

| 事项 | 本工具的做法 |
| --- | --- |
| 全局内核参数 | **不改**，`ptrace_scope` 保持系统默认 1 |
| 常驻 root | **不需要**；`install_capability.sh` 一次性使用 sudo 设置文件能力 |
| 权限范围 | 仅 `~/.local/share/wechat-rt-hook/wxrt-python` 这一个解释器副本拥有 `CAP_SYS_PTRACE` |
| 插桩点数量 | 默认 **3 个**（接收 parser + 出向 2 个）；`PROFILE=receive` 时降到 **1 个** |
| 对客户端的影响 | 函数入口被写入内联跳板（Frida Interceptor 的标准行为）；不改磁盘文件、不改配置、不发任何网络请求 |
| 只读性 | agent 只读内存并 `send()` 事件；不写微信数据、不改微信逻辑 |
| 本地落盘 | 事件文件 **0600**，所在目录 **0700**（默认 `~/.local/share/wechat-rt/`）；不再默认写 `/tmp` |
| 本地监听 | UDS socket **0600**；WebSocket 默认绑 `127.0.0.1`（改成非回环地址会打印警告） |
| 调试模式 | `probe` 默认关闭（开启会 dump 对象原始内存，仅用于排障） |
| 撤销 | `kill "$(cat ~/.local/share/wechat-rt/receiver.pid)"` 停止唯一 receiver；`tools/install_capability.sh --uninstall` 移除能力 |

**最小化插桩**（只关心收消息时用）：

```bash
PROFILE=receive bash start_receiver.sh
```

这会生成一份只保留接收侧 hook 的配置副本，出向与同步路径的插桩完全不安装。

> 若要求**连进程内跳板都没有**（纯内核侧观测），需要 eBPF/uprobe 后端：
> 本机已实测内核支持（`CONFIG_UPROBES=y`、BTF 存在、raw tracefs 可对微信注册 uprobe），
> 但 bpftrace 对 stripped 二进制无法解析地址，且该内核不接受 `$argN` 取参形式，
> 完整实现需另写 BPF 程序（maps + ring buffer）。见 `docs/risk-assessment.md §3`。
