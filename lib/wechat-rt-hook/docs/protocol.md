# 事件与传输协议（wechat-rt-hook）

本文描述 agent 发什么、receiver 怎么规范化、以及三种出口的线格式。所有结论来自源码：
`agent/wechat_rt_agent.js`、`receiver/schema.py`、`receiver/dedup.py`、`receiver/pipeline.py`、`receiver/sinks.py`。

## 1. 事件来源与类型

agent 用 `send()` 发出以下 payload（`event` 字段区分）：

| `event` | 产生者 | 是否进入 pipeline |
| --- | --- | --- |
| `message` | AddMsg 解析 Hook（接收）/ MicroMsgRequestNew Hook（出向）/ `rpc.selftest*` | ✅ 只有这一种 |
| `agent_ready` | agent 启动完成，含 `verification` / `identity` / `outgoingIdentity` / `hooks` | ❌ 仅观测 |
| `sync_batch` | `AddMessageListToDBForSync` 探针，含 `count` | ❌ 仅观测 |
| `log` | `log()` / `logErr()`，含 `level`、`message` | ❌ 仅观测 |
| `error` | 引导失败：`module-not-found` / `missing-version-config` / `identity-check-failed` / `outgoing-identity-check-failed` | ❌ 仅观测 |

`receiver/frida_source.py` 只把 `event == "message"` 交给 `Pipeline.submit()`；其余一律丢弃，因此 UDS/WS/JSONL 里**只会**出现消息事件。

### message 原始字段（agent 侧）

```json
{"schema":"wechat-rt.event/v1","event":"message","msgId":"778900","msgType":1,
 "roomId":"44556677@chatroom","senderId":"wxid_alice_0003","toUser":"wxid_me_0002",
 "newMsgId":"7418529630123456789","content":"group message body",
 "timestamp":1757500000,"timestampSource":"msg_ctime",
 "isGroup":true,"recvTimeMs":1757500000123,"source":"addmsg_parse","version":"4.1.13.9",
 "seq":1,"pid":1234,"tid":1234}
```

- `roomId`：私聊为 `null`；群聊为 `...@chatroom`。
- `senderId`：私聊 = `fromUser`；群聊优先取 `fromUser`，若 `fromUser == roomId` 则从 `content` 开头 `wxid:\n` 切出（`:` 位置须在 1..64 之间），切不到就回落为 `fromUser`，并把前缀从 `content` 移除。
- `content` 可能为 `null`（字段缺失/解码失败）；图片/表情/XML 等类型的 `content` 是原始 XML 文本。
- `timestamp`：真机默认来自服务器 `CreateTime`（AddMsg field 9 @ `+0x48`），此时 `timestampSource = "msg_ctime"`；
  字段缺失或不合理（超前 >60 s、过旧 >24 h、非数字）时回退 `floor(recvTimeMs/1000)` 且
  `timestampSource = "recv_time"`。真机实测 38/38 条为 `msg_ctime`。
- `newMsgId`：AddMsg field 12 @ `+0x50` 的 uint64（服务端消息 id / svrid），无值为 `null`；
  `toUser` 与 `newMsgId` 都**不在** 14 键内，会被 receiver 放进 `extra`。

### 出向（自己发出的）message 原始字段

来自 `micromsg::MicroMsgRequestNew`（发送请求里的单条消息），**没有服务端 id**：

```json
{"schema":"wechat-rt.event/v1","event":"message","direction":"out","msgId":"",
 "msgType":1,"roomId":null,"senderId":"wxid_me","toUser":"wxid_friend",
 "newMsgId":null,"clientMsgId":"4118636675","content":"hello",
 "timestamp":1789109137,"timestampSource":"out_req_ctime","isGroup":false,
 "recvTimeMs":1789109137744,"source":"out_msg_req","version":"4.1.13.9","seq":11,"pid":406,"tid":426}
```

- `msgId` 恒为空串，`newMsgId` 恒为 `null`；去重靠 `clientMsgId`（客户端本地序号，uint32）。
- `timestamp` 来自客户端 `CreateTime`（field 4 @ `+0x1c`，**秒级**）；
  不合理时回退本地时间且 `timestampSource = "recv_time"`。
- `roomId`：`toUser` 以 `@chatroom` 结尾时为该群，否则 `null`（私聊）。
- `senderId`：优先用 agent 从接收路径自动学到的本机 wxid，其次用 `config → outgoing.ownWxid`。
- `direction` / `toUser` / `clientMsgId` 会被 receiver 放进 `extra`。

## 2. 规范化（`normalize_event`）

接收端对任何输入都**不抛异常**，一律强制规范化。输出键固定 14 个；输入里其它键原样塞进 `extra`
（若输入自带 `extra` dict，则与之**合并**：先取输入的 `extra`，再用其它未知键覆盖同名项）：

```
schema event msgId msgType roomId senderId content timestamp timestampSource isGroup
recvTimeMs source seq extra
```

| 规则 | 行为 |
| --- | --- |
| `roomId` 空/缺失 | 视为私聊，`isGroup=false` |
| `roomId` 以 `@chatroom` 结尾 | 群聊（大小写不敏感）；或 `isGroup` 为真值字符串 `1/true/yes/y/on` |
| 群聊且 `senderId` 为空或等于 `roomId` | 用正则 `^([^\s:]{1,128}):\n` 从 `content` 拆出 sender，并剥离前缀 |
| `recvTimeMs <= 0` 或非数字 | 用 host 当前毫秒时间补齐 |
| `timestamp > 0` | 保留，`timestampSource` 取输入值（仅接受 `msg_ctime`/`out_req_ctime`/`recv_time`，否则按 `msg_ctime`） |
| `timestamp <= 0`/缺失 | `timestamp = recvTimeMs // 1000`，`timestampSource = "recv_time"` |
| `content` 为 `null` | 保持 `null`（不会被转成 `"None"`） |
| `msgId`/`msgType`/`seq` 类型不对 | 尽力强转，失败取默认（`""` / `0` / `0`） |
| 输入自带 `extra`（dict） | 与其它未知键合并后放入输出的 `extra`（同名时其它未知键优先） |
| 整个输入不是 dict | 全部取默认值，仍产出一条事件 |

## 3. 去重键与时间窗（两层）

**agent 层**（`dedupSeen`，`config/versions.json → agent`）：

- 键（按优先级）：
  1. 出向事件 → `out:<timestamp>:<clientMsgId>`（一次发送会触发 `ByteSizeLong` 与
     `SerializeWithCachedSizes` 两次调用，靠它合并成一条）；
  2. `newMsgId` 非空且非 `"0"` → `nm:<newMsgId>`（64 位服务端 id，首选）；
  3. `msgId` 非空且非 `"0"` → `id:<msgId>`；
  4. 否则 → `h:<senderId>|<roomId>|<msgType>|<timestamp>|<content 前 32 字符>`。
- 窗口 `dedupTtlMs = 300000`（5 分钟）；容量 `maxDedupEntries = 20000`，超限先按 TTL 清理、再丢最旧键。
- 连续 32 次异常（`errorBudget`）后 agent 自禁用并打日志（接收/出向/同步三处共用该预算）。

**receiver 层**（`receiver/schema.py::default_dedup_key` + `receiver/dedup.py`）：

- 键：`msgId` 非空时就是 `msgId`；否则若 `extra.clientMsgId` 非空则用
  `"out|{roomId}|{timestamp}|{clientMsgId}"`（出向消息没有服务端 id）；否则
  `"{roomId}|{senderId}|{timestamp}|{content}"`（缺值渲染成 `None`/空串，因此字段全缺的事件彼此仍可去重）。
- 窗口默认 `600` 秒，容量上限 `10000`：过期键按插入顺序剪枝，重复命中会刷新时间戳并移到队尾（LRU 语义）。
- 重复事件被静默丢弃，只累加统计计数器，不落任何 sink。

## 4. UDS 行协议（`--socket PATH`）

- `UnixSocketSink` 在 `PATH` 上 `bind/listen`；若文件已存在会先 `unlink`（支持残留 socket 重启），退出时再删除。
- 传输：**newline-delimited JSON**，UTF-8，每条事件一行（`\n` 结尾），一行一个完整 JSON 对象。
- 单向广播：连接后立即开始收数据；服务端会读取并丢弃客户端发来的字节，只用来感知断连。
- 读取端示例：`socat - UNIX-CONNECT:/tmp/wechat-rt.sock` 或 `tools/mock_agent.py` 里的 `SocketObserver`。
- 连接数无上限，慢客户端写失败即被静默摘除（`SIGPIPE` 被忽略），不影响其它客户端。
- 该通道**没有**控制命令；需要 ping/subscribe 请用 WebSocket。

## 5. WebSocket 协议（`--ws-port PORT [--ws-host ADDR]`）

最小 RFC 6455 实现：握手 + 服务端文本帧广播 + 客户端 ping/close 处理。

**握手**：标准 `Upgrade: websocket` 请求；服务端校验存在 `Sec-WebSocket-Key`，应答

```
HTTP/1.1 101 Switching Protocols
Upgrade: websocket
Connection: Upgrade
Sec-WebSocket-Accept: base64(sha1(key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"))
```

缺失 key 返回 `HTTP/1.1 400 Bad Request` 并断开；握手头超过 64 KiB 或 10 秒内未完成也断开。

**数据帧**：服务端每个事件发一个**未掩码 text 帧**，载荷是 UDS 里同一条 JSON 行。

**控制命令**（客户端发 masked text 帧，内容为 JSON 对象，`cmd` 字段大小写不敏感）：

| 请求 | 应答（text 帧） |
| --- | --- |
| `{"cmd":"ping"}` | `{"type":"pong"}` |
| `{"cmd":"subscribe"}` | `{"type":"subscribed","ok":true}`，并保留连接继续广播 |

`subscribe` 只表示"我准备好收数据了"；不解析 `room` 等过滤参数，服务端对所有客户端全量广播。

**其它帧行为**：客户端 ping 帧回 pong（RFC 6455 层，与 `cmd:ping` 不同）；close 帧回 close 后断开；分片帧按 `CONT` 续接成完整消息；未掩码的客户端帧、载荷超过 1 MiB（`_WS_MAX_FRAME`）、非法 opcode 一律只断开该连接。

## 6. 错误处理与降级

**agent 侧**：拦截器回调内异常绝不外抛；内存读取前做可读页范围检查，失败返回 `null` 而不是崩溃。

| 情形 | agent 行为 | 观测点 |
| --- | --- | --- |
| `config/versions.json` 无 `defaultVersion` 块 | 发 `error: missing-version-config`，不 attach | `error` 事件 |
| 找不到 `module`（默认 `wechat`） | 发 `error: module-not-found`，不 attach | `error` 事件 |
| vtable slot[2]/slot[8] 不匹配 | 发 `error: identity-check-failed`，不 attach（除 `force`） | `agent_ready.identity.ok=false`、`hooked=false` |
| 序言读不到 | `verification: read-error`，不 attach | `log` error |
| 序言字节不符 | `verification: prologue-mismatch`，不 attach | `log` error + `verify_agent.py` 退出码 5 |
| onLeave 返回值非 0（解析失败） | 直接丢弃该次回调，不构造事件 | 无 |
| `msgId` / `content` 解码失败 | `msgId=""`、`content=null`；去重回落到哈希键 | 事件仍发出 |
| 连续 32 次回调异常 | `state.disabled=true`，后续回调直接 return | `rpc.status().disabled` |
| panic-free：`msgPtr` 空或不可读 | 跳过，不发出事件 | 无 |

**receiver 侧**：

| 情形 | 行为 |
| --- | --- |
| `frida` 未安装（默认模式） | 日志报错并 `return 2`（`EXIT_FRIDA_UNAVAILABLE`），提示 `pip install frida` 或改用 `--no-frida` |
| attach 失败 / agent 脚本不存在 / 加载失败 | 同样 `return 2`，不崩溃。默认脚本由 `default_agent_path()` 解析为 `agent/wechat_rt_agent.js`（缺失时回退 `agent/agent.js`） |
| 配置缺失或 JSON 非法 | `load_config()` 记 warning 并注入 `{}`，agent 随后报 `missing-version-config` |
| 非 JSON 行 / 非对象 JSON 行 | 计入 `bad_input`，跳过，进程继续；汇总行打印 `bad_input=N` |
| 单条事件字段畸形 | `normalize_event()` 强转兜底，永不抛 |
| 自定义 dedup key 抛异常 | 记 warning，回退默认键；若仍失败则计 `errors` 并跳过该事件 |
| 任一 sink 抛异常 | 计 `errors`、记录最近 20 条错误，其它 sink 继续 |
| 无任何 sink | 照常计数，日志提示 `no sinks configured` |
| `--no-frida`/`--stdin` 下给了 `--process/--pid` | warning：`--process/--pid ignored in stdin mode` |

**退出与会话收尾**：`SIGINT`/`SIGTERM` 触发优雅关闭；结束时必打一行汇总

```
receiver summary: received=20 published=20 duplicates=0 errors=0 bad_input=0 elapsed=0.318s
```

退出码：`0` 正常（含 stdin 模式读到 EOF），`2` Frida 不可用/attach 失败，`1` 未预期异常。
