# 运行时风险调查结论与处置

> 针对交付包在当前形态下的"可被观察特征"风险清单，本文逐条**对着源码与实测**核对，
> 区分三类：① 本轮已消除；② 已降低但无法归零；③ 结构性代价，只能选择接受或更换方案。
>
> 所有"已消除/已降低"的结论都附可复现命令；未实测的部分明确标注为"未验证"。

---

## 0. 结论摘要

| 原始风险清单中的项 | 核对结果 | 现状 |
| --- | --- | --- |
| 要求关闭/放宽 ptrace 限制（`kernel.yama.ptrace_scope=0`） | 清单准确，但**技术上有正统替代** | ✅ **已消除**：改成给一个解释器副本 `CAP_SYS_PTRACE`，`ptrace_scope` 保持默认 1 |
| 明文持续落消息内容（`/tmp/.../events.jsonl`） | 准确：`JsonlSink` 用 `open(path,"a")`，权限取决于 umask | ✅ **已消除**：文件 0600 + 目录 0700，并收窄既有宽松权限 |
| UDS socket 无显式权限 | 准确：`UnixSocketSink.start()` bind 后未 chmod | ✅ **已消除**：bind 后 chmod 0600 |
| 本地开放 WebSocket | 部分准确：默认已是 `127.0.0.1`，不是 0.0.0.0 | ⬇️ **已降低**：默认保持 loopback，绑非回环地址会打印警告 |
| 默认挂 4 个插桩点（收 1 + 发 2 + 同步 1） | **准确**，且同步路径那一个不产生消息事件 | ✅ **已降低**：默认 3 个；`PROFILE=receive` 降到 **1 个** |
| PROBE 模式 dump 原始内存 | 准确（默认关闭，需显式开启） | ⬇️ 保持默认关闭，文档标注为排障专用 |
| Frida attach / agent 注入 / 函数入口改写 | 准确，这是**当前方案**的本质 | ⚠️ **有替代**：内核侧 uprobe 后端已在真机跑通原型（§3.2），不再注入模块/跳板 |
| 精确逆向 RVA/vtable/prologue 表 | 准确，但这是所有同类方案的共同前提 | ❌ **不可消除**（生态现状见 `research-injection-methods.md`） |
| 枚举模块/内存映射、`Process.getModuleByName` | 准确 | ❌ 属 Frida API 正常使用面，随 attach 必然存在（内核侧后端不需要） |
| `pgrep`/`pkill`/`setsid nohup` 组成"后台控制器"行为画像 | 准确（进程管理行为） | ⬇️ **已降低**：文档给出前台直跑方式；不再使用宽松 pkill 模式 |
| `verify_agent.py` 有 `device.spawn()` | 准确，但**不是默认链路**（需显式 `--spawn`） | ✅ 默认不触发 |

**一句话**：清单里属于"权限与数据卫生"的那一类问题，本轮**全部处理掉**；
属于"Frida 注入 + 函数级插桩"的那一类，是当前方案的固有代价——但**已有可落地的替代**
（内核侧 uprobe，§3.2 已在真机解出真实消息），是否切换取决于能否接受"root 一次 + `--unsafe`"。

---

## 1. 已消除项（含验证）

### 1.1 全局 `ptrace_scope` 降级 → 单进程 capability

`start_receiver.sh` 原先要求 `echo 0 > /proc/sys/kernel/yama/ptrace_scope`。
现在改为：把 `CAP_SYS_PTRACE` 只授予一个专用解释器副本（`tools/install_capability.sh`）。

实测（`ptrace_scope=1`，即 Ubuntu 默认值）：

```
=== 1. plain python3 at scope=1 (expected: attach denied) ===
  ERROR receiver: could not attach to wechat: unable to access /proc/406/mem: Permission denied
  exit=2
=== 2. capability wrapper at scope=1 (expected: attach + events) ===
  INFO receiver.frida_source: attaching to wechat
  INFO receiver: receiver running; press Ctrl+C to stop
=== 3. hook status ===
  OK: hooked ['addmsg_parser@...', 'out_bytesize@...', 'out_serialize@...', ...] on wechat@0x5e0f8aba7000
  OK: class identity proven (...)
=== 4. WeChat health ===
  PASS: wechat still running
ptrace_scope is left at 1
```

复现：`bash tools/exp/wsl_cap_acceptance.sh`

- 生效范围：仅 `~/.local/share/wechat-rt-hook/wxrt-python`（及其子进程）可 ptrace；
- 不需要常驻 root；撤销：`tools/install_capability.sh --uninstall`；
- **文件权限为 0700（本轮加固）**：文件能力是给"执行这个文件的人"，所以世界可执行的副本
  会把 `CAP_SYS_PTRACE` 发给本机所有用户。同时：**绝不要**把它打在公共解释器
  （`/usr/bin/python3`）上；`#!` 脚本上 `setcap` 无效（内核把能力应用到解释器而非脚本）。
- 代价：Python 小版本升级后需重跑一次安装脚本（能力绑在文件 inode 上）。

> 注：内核还提供 `prctl(PR_SET_PTRACER, tracer)`——由**被跟踪进程**声明许可，可免能力。
> 但那要求我们改变微信的启动方式（如 `LD_PRELOAD` 注入一段 prctl 调用），等于引入另一种
> 更强的"改客户端"手段，与本目标相反，故不采用。

### 1.2 落盘与本地通道的权限

| 位置 | 改动 |
| --- | --- |
| `receiver/sinks.py::JsonlSink.__init__` | 用 `os.open(..., 0o600)` 创建；父目录 0700；对已存在的宽松文件执行 `chmod 0600` |
| `receiver/sinks.py::UnixSocketSink.start` | `bind()` 之后 `chmod 0600` |
| `receiver/sinks.py::WebSocketSink.start` | 绑定地址非回环时打印警告（默认 `127.0.0.1`） |
| `dist/start_receiver.sh` | 默认目录从 `/tmp/wechat-rt` 改为 `~/.local/share/wechat-rt`（0700），日志 0600 |

新增 3 项回归测试（`tests/test_receiver.py`）：

```
test_jsonl_file_and_dir_are_owner_only
test_jsonl_narrows_a_pre_existing_wide_mode
test_socket_file_is_owner_only
---
Ran 70 tests in 3.863s
OK (skipped=5)
```

### 1.3 插桩点最小化

`config/versions.json` 里 `syncSink.enabled` 改为 `false`：
它只是 `AddMessageListToDBForSync` 的批量计数探针，**不产生任何消息事件**，
却是第 4 个函数级插桩点。默认插桩从 4 个降到 3 个（接收 1 + 出向 2）。

新增 `PROFILE=receive`：

```bash
PROFILE=receive bash start_receiver.sh
```

会生成一份只保留接收侧配置的副本（`outgoing.enabled=false` + `syncSink.enabled=false`），
只安装 **1 个**插桩点。只关心"收消息"的场景应当用它。

### 1.4 进程管理行为

- 不再用 `pkill` 停旧实例后立即替换；启动脚本持有继承式单实例锁，已有 receiver 时直接拒绝启动；
- 文档给出**不拉起后台进程**的等价前台用法：
  `python3 -m receiver --process wechat --config config/versions.json --socket ... --jsonl ...`
  （需要能力解释器时把 `python3` 换成 `~/.local/share/wechat-rt-hook/wxrt-python`）。

---

## 2. 对原清单的几处更正

1. **"`ptrace_scope=0` 是必须的"** —— 在给出 capability 方案后不成立（见 §1.1）。
   原清单依据的是改造前的 `start_receiver.sh`。
2. **"脚本自己承认 Hook 会留下入口修改特征"** —— 指的是
   `agent/wechat_rt_agent.js::looksIntercepted()`。它的用途是**兼容性**判断：同一个入口
   可能已被另一个 receiver 或调试器挂过（入口变成 `e9` / `ff 25`），此时类身份校验仍然通过，
   就照常 attach 而不是拒绝。它不是风险自证，但它确实**间接确认了 Frida 的改写行为**——
   这一点原清单的理解没有错。
3. **"WebSocket 默认开放"** —— 默认是 `127.0.0.1`（`receiver/__main__.py` 的 `--ws-host`
   默认值），不是 `0.0.0.0`。风险等级应下调一档；本轮补了非回环地址的显式警告。
4. **"`verify_agent.py` 会 spawn"** —— `--spawn` 是可选参数，`check.sh` /
   `final_verify.sh` 走的都是 `--process`（attach 已有进程），默认链路不 spawn。
5. **自检代码写内存（`Memory.alloc`/`writePointer`）** —— 只出现在 `rpc.selftest` /
   `selftestOut` 的合成对象构造里，用于离线验证字段偏移，**不在正常收发路径上**。

---

## 3. 结构性不可消除项

### 3.1 Frida attach + 进程内插桩

| 特征 | 说明 |
| --- | --- |
| `frida.attach("wechat")` | 附加到非子进程本身就是调试行为 |
| agent 注入（`create_script().load()`） | 目标进程内新增 GumJS 运行时与线程 |
| `Interceptor.attach()` × 3 | 函数入口被写入内联跳板（`e9` / `ff 25`），可执行内存出现跳板 |
| `Process.getModuleByName` / `enumerateModules` / `findRangeByAddress` | 典型动态分析 API |
| 精确 RVA + vtable + prologue 配置表 | 与静态逆向强绑定 |

**为什么不能在同方案内规避**：要做到"消息刚被解析完就拿到结构化字段"，就必须在
该函数执行的**那一刻**处于其调用路径上。生态里的实时方案只有三条路
（见 `docs/research-injection-methods.md` §4）：注入进程、落盘改客户端、提权调试。
`inject-survey` 的调查结论是：**"不改客户端 + 不提权 + 实时取内部函数"在公开生态里不存在**。

### 3.2 唯一能进一步降低"进程内改动"的方向：内核侧 uprobe —— **已在真机跑通**

内核侧 uprobe 不在目标地址空间注入模块或运行时，只在函数入口装内核态断点。
本轮把它从"看起来可行"推进到"**在真实微信上解出真实消息**"：

```
$ sudo bpftrace --unsafe -e 'uprobe:/opt/wechat/wechat:0x7dd4440 { printf("%lx\n", arg0) }'
Attaching 1 probe...
HIT 7e6d4d7f6150

$ sudo bpftrace --unsafe recv_unsafe.bt      # uprobe 存 this + uretprobe 解字段
MSG msgId=417234186 type=1 ctime=1789112511 from=43742834907@chatroom content=wxid_8ck23ik8kb6t22:
MSG msgId=1792326252 type=3 ctime=1789112521 from=45374759787@chatroom content=songmingsongming:
MSG msgId=101328986 type=49 ctime=1789112524 from=49288330907@chatroom content=wxid_5j4d85dbjl2s22:
... 90 秒内 11 条真实消息（msgId / type / ctime / fromUser / content 全部正确）
```

复现：`bash tools/exp/wsl_ebpf_unsafe_test.sh 90`

**关键细节（踩过的坑）**：

| 事实 | 说明 |
| --- | --- |
| 内核 uprobe 的 offset 是**文件偏移** | 微信 `vaddr = fileoff + 0x1000` → `0x7DD5440→0x7DD4440`、`0x79D33D0→0x79D23D0`、`0x79D32C0→0x79D22C0`（`tools/exp/wx_uprobe_offsets.py` 自动换算） |
| `bpftrace` 的 `0xNNN` 在**安全模式**按 vaddr 解析（查符号表） | stripped 目标直接 `Could not resolve address` |
| **`--unsafe` 后数字被原样当文件偏移** | 这是让 stripped 目标可用的开关（`linux-trace-survey` 从 bpftrace 源码 `attached_probe.cpp` 给出依据，本机实测确认） |
| 该内核不接受 `$argN` 形式 | 用 `%di` / `arg0` 等寄存器形式 |
| 需要 root（或 `CAP_BPF`+`CAP_PERFMON`） | 可以用 `sudo` 只在启动时使用，不需要常驻 root |
| 会打印 `Misaligned probes can lead to tracee crashes` | 因为 stripped 无法自查指令边界 → **offset 必须准确**；我们的 offset 来自 `.eh_frame_hdr` 精确函数入口 + 序言字节校验，可以满足 |
| 仍然会写 1 字节 `int3` | 由内核写入目标的**私有**映射页（磁盘文件不变），卸载时还原；不等于"完全不碰" |

**结论**：内核侧后端**可行且已验证**，能把 §3.1 的"注入模块 + 跳板"降为
"内核断点 + 1 字节 int3"，代价是 **root 一次**、`--unsafe`、以及需要一套
offset 校验与 bpftrace 输出解析。它**不能**消除"了解内部 RVA/字段布局"这件事。

同时被本轮排除的其它路线（详见 `docs/research-linux-tracing.md`）：

| 路线 | 排除原因 |
| --- | --- |
| perf 硬件断点 | 不改目标代码、不受 Yama，但本机实测自监控必卡死、跨进程偶发挂住、每次命中 ~0.77 µs 把目标拖慢约 380×、x86 只有 4 个槽位 |
| `process_vm_readv` / `/proc/<pid>/mem` | 同样走 `PTRACE_MODE_ATTACH_*`，**同样受 Yama 约束**，绕不过 |
| `perf probe` | 本机未装且版本不匹配；语法只接受符号名/源码行，无裸地址形式 |
| `LD_PRELOAD` / frida-gadget | 只能拦动态符号（PLT），命中不了我们已知的内部 RVA |
| `PR_SET_PTRACER` | 需被跟踪进程主动调用 → 必须改微信启动方式 |
| Frida `spawn`（`frida -f`） | 确实**不需要** `ptrace_scope=0`（子进程 `PTRACE_TRACEME` 属"后代例外"），但会重启微信，且 crashpad/AppEx 等子进程需要 child gating |
| 内核侧 socket 层 kprobe/fentry | 真正"一个字节都不动"，但只能看到加密后的字节流，拿不到明文消息 |

---

## 4. 客户端检测面 vs 服务端检测面

原清单的判断是：**服务端看到的仍是官方客户端的正常收发**，风险路径是
"本地检测到被调试 → 遥测/状态变化 → 后端处置"。这一判断与代码事实一致：

- 不做（README 已明确排除）：发消息机器人、登录协议、心跳修改、MMTLS 解密/重放、
  调接口批量操作、自动加好友/拉群；
- 事件通道是**本地** UDS/WS/JSONL，不向任何远端发送数据；
- agent 只 `send()` 到 Frida 消息通道，没有网络写入。

因此本工具**不改变微信的网络行为模型**，也不产生典型机器人流量特征。

至于"是否真的存在此类客户端完整性自检/遥测、阈值与处置规则"，**本包无法确认，
也不应作为事实陈述**。可以确定的只有各层"可见特征"的存在性，见 §3.1。

按"最可能被客户端自身发现"排序（本工具的实际暴露面）：

1. **tracer 状态**（ptrace/调试寄存器/`/proc/<pid>/status` 的 `TracerPid`）——已从"全局放宽"降为"单进程能力"；
2. **注入模块与线程**（Frida agent 在目标内可见）；
3. **函数入口字节变化**（3 处或 1 处，取决于 PROFILE）；
4. **可执行内存中的跳板**；
5. **异常模块/内存区域**；
6. 本地落盘与监听端口（已收紧，且不再默认落 `/tmp`）。

---

## 5. 残余风险与建议

| 残余项 | 建议 |
| --- | --- |
| 目标进程内可见的 Frida agent / 跳板 | 需要时改装内核侧 uprobe 后端（§3.2 已跑通原型） |
| 只关心收消息的场景仍装着 3 个插桩点 | 用 `PROFILE=receive` 降到 1 个 |
| `/proc/<pid>/status` 出现 `TracerPid` | 无法隐藏（除非内核侧方案）；保证只在需要时运行 |
| 能力解释器被本账号其它程序滥用 | 已 0700（仅本用户可执行）；仍需保证该账号本身可信 |
| Python 升级后能力副本失效 | 升级脚本后重跑 `tools/install_capability.sh` |
| 事件文件被同机其它用户读取 | 已 0600/0700；如需更强隔离，把 `JSONL` 指到加密卷或缩短保留期 |
| WebSocket 被改成非回环地址 | 现会打印警告；跨机使用必须自建鉴权与加密（本工具不含鉴权） |
| 合规/账号风险 | 自行评估所在司法辖区与账号使用条款；本工具只读本机进程内存 |

---

## 6. 如何复现本文结论

```bash
# 权限模型（负对照 + 正例）
bash tools/exp/wsl_cap_acceptance.sh

# 内核能力（uprobe/BTF/btfrace 可用性）
bash tools/exp/wsl_cap_probe.sh
bash tools/exp/wsl_uprobe_capability_probe.sh

# uprobe offset 语义（文件偏移 vs vaddr）与 bpftrace 解析差异
bash tools/exp/wsl_uprobe_test2.sh
bash tools/exp/wsl_ebpf_attach_forms.sh
bash tools/exp/wsl_ebpf_einval_isolate.sh

# 内核侧后端在真实微信上解出真实消息（需先停掉 Frida receiver）
bash tools/exp/wsl_ebpf_unsafe_test.sh 90

# 数据卫生回归
python3 -m unittest discover -s tests     # 70 OK(skipped=5)
```

### 交叉参考

- `docs/research-injection-methods.md` —— 生态里 21 个微信相关项目的注入/观测技术对比
  （结论：**"不改客户端 + 不提权 + 实时取内部函数"在公开生态里不存在**）
- `docs/research-linux-tracing.md` —— Linux 侧各方案的官方文档/源码级出处
  （Yama 语义、Frida spawn 依据、uprobe offset 语义、硬件断点实测、`process_vm_readv` 约束）

---

## 7. 决策记录

| 日期 | 决策 | 依据 |
| --- | --- | --- |
| 2026-09-11 | **采用单进程 `CAP_SYS_PTRACE` 取代全局 `ptrace_scope=0`** | 实测负对照成立、微信无异常、`final_verify.sh` 在 scope=1 下 7/0 |
| 2026-09-11 | **默认关闭同步路径探针，出向保留；提供 `PROFILE=receive`** | 该探针不产生消息事件，却增加第 4 个插桩点 |
| 2026-09-11 | **落盘/本地通道收紧为 0600/0700** | 事件含消息正文与 wxid |
| 2026-09-11 | **暂不实现内核侧 uprobe 后端**（已评估：`docs/risk-assessment.md §3.2` 真机跑通原型） | 需要 root 一次 + `bpftrace --unsafe`，并需新增后端与偏移校验；当前 Frida + capability 方案已满足"不改全局配置、最小插桩、数据卫生"的目标 |

> 若后续决定切换：`§3.2` 已给出可复现命令（`tools/exp/wsl_ebpf_unsafe_test.sh`）、
> 偏移换算（`tools/exp/wx_uprobe_offsets.py`）、以及必须保留的安全前提
> （offset 必须来自 `.eh_frame_hdr` 精确入口并做序言校验，否则 `--unsafe` 的错位探针可能让被跟踪进程崩溃）。
