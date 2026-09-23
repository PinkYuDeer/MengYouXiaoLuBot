# 触发点追查：读者 open/close churn 是否会截断 `-shm`？

> 任务：`task-4`（sigbus-analyst，承接 task-3）· 写入域：`.runtime/shm_trigger/`、本文件
> 环境：WSL2 Ubuntu-24.04，kernel `6.6.114.1-microsoft-standard-WSL2`，ext4 (`/dev/sdf`)；
> Python 3.12.3 + sqlcipher3-binary 0.6.0（SQLCipher 4.12.0 community / **SQLite 3.51.1**）
> 全部合成实验只用 `/tmp/shm_trigger/<mode>/` 下的一次性 WAL 库（随机 96-hex raw key，绝不打印）；线上库只做 **stat / inotify / /proc/locks** 观察，从未打开。
> 注意：实验期间 WSL `/tmp` 被 systemd tmpfiles 清空过一次，探针 venv 已迁到 `/home/pinky/dbprobe-venv`（脚本支持 `PY=` 覆盖）。

## 0. 结论（verdict）

**churn 假说（"读者每轮 close/open 释放锁 → 下一次 open 在微信脚下 reinit `-shm`"）不成立。**
实测：只要还有任意一个连接挂在同一个库上（我们的缓存读连接或写连接），churn 者 **每次 open 都不会截断 `-shm`**——
3 次 20 s 重跑共 **~590 次 open → 0 次 `ftruncate(-shm)`**，且 DMS 锁在 80/80 个采样点都被持有。
churn 者只有在"自己是唯一附着者"时才会成为 first opener 并截断：`no_rival` 模式 **60 次 open → 60 次 `ftruncate64(-shm, 3)`**。

但假说所指向的**机制本身是真的、而且致命**：`-shm` 同 inode 就地截断到 **3 字节**（正是 SQLite 3.51.1 自己用的值）会立刻杀死仍持有映射的进程——
缓存读连接 SIGBUS（故障偏移实测 `file_offset=4096`），写连接同样 SIGBUS。因此"缓存连接"**不能**消除 SIGBUS 风险（与 task-3 e5 一致），
它只是把 attach/detach 面从 101 次 `mmap(-shm)`/100 轮询降到 1 次，并修掉 `.db` 换 inode 的陈旧读。生产触发点仍未找到（候选见 §6）。

## 1. 实验脚本（可重跑，机器可读）

| 脚本 | 作用 |
|---|---|
| `wsl_shm_churn.py --all` | 7 个模式：`churn` / `control` / `no_rival` / `churn_no_victim` / `truncate3_reader` / `truncate3_writer` / `writer_gone_churn`；每个模式 fork 出 W(写者) A(缓存读) B(churn) C(观察者)，输出 `results/<mode>/summary.json` 与各角色 `*.jsonl` |
| `shmtrace.c` → `/tmp/shm_trigger/libshmtrace.so` | LD_PRELOAD：按 `pid` 记录 `open/mmap/munmap/unlink/ftruncate/truncate`，并可选（`SHM_FATAL_PROBE=1`）在 SIGBUS 时打印 `si_addr`+映射+**文件偏移** |
| `run_shm_churn.sh` | 编译 shim 并跑 7 模式矩阵（`PHASE_SECONDS`/`INTERVAL`/`PY` 可覆盖） |
| `run_churn_repeats.sh` + `summarize_runs.py` | `churn`/`churn_no_victim`/`control` 各 3 次 20 s 重跑，紧凑汇总 |
| `run_truncate_bisect.sh` + `summarize_bisect.py` | 截断尺寸二分（0…16384），定位读者死亡阈值 |
| `wsl_shm_live_watch.py` | 线上只读观察：inotify + 5 ms stat + `/proc/locks`，420 s |

```bash
# 注：环境变量要在 bash 内部设置才会传进 WSL
wsl -d Ubuntu-24.04 -- bash -lc 'PY=/home/pinky/dbprobe-venv/bin/python \
  bash /mnt/c/Users/pinky/Desktop/WorkSpace/0-local/ai/codex/wechat/.runtime/shm_trigger/run_shm_churn.sh'
wsl -d Ubuntu-24.04 -- bash -lc 'PY=/home/pinky/dbprobe-venv/bin/python \
  bash /mnt/c/Users/pinky/Desktop/WorkSpace/0-local/ai/codex/wechat/.runtime/shm_trigger/run_churn_repeats.sh'
wsl -d Ubuntu-24.04 -- bash -lc 'PY=/home/pinky/dbprobe-venv/bin/python \
  bash /mnt/c/Users/pinky/Desktop/WorkSpace/0-local/ai/codex/wechat/.runtime/shm_trigger/run_truncate_bisect.sh'
wsl -d Ubuntu-24.04 -- /home/pinky/dbprobe-venv/bin/python \
  /mnt/c/Users/pinky/Desktop/WorkSpace/0-local/ai/codex/wechat/.runtime/shm_trigger/wsl_shm_live_watch.py --seconds 420
```

## 2. 实验 1+2：churn 与 control（各 3 次 20 s 重跑，~198 轮/次）

`B` = 旧 bot 行为（open+key+query+close，每 100 ms），`A` = 缓存 `mode=ro` 读连接（每 50 ms 读），
`W` = 写者（每 200 ms commit，父进程），`C` = 观察者（5 ms stat + inotify + /proc/locks）。

| 运行 | 模式 | B 的 `open(-shm)` | B 的 `ftruncate(-shm)` | A 的 truncate | W 的 truncate | DMS 锁 持有/空闲采样 |
|---|---|---|---|---|---|---|
| churn_1/2/3 | W+A+B(churn) | 197 / 197 / 198 | **0 / 0 / 0** | 1（自身首次 attach） | 0 | **80/0 · 80/0 · 80/0** |
| control_1/2/3 | W+A+B(cached) | 1 / 1 / 1 | **0 / 0 / 1**（run3 里 B 抢到 first opener） | 1 / 1 / 0 | 0 | 80/0 · 80/0 · 80/0 |
| churn_no_victim_1/2/3 | W+B(churn) | 198 / 198 / 197 | **3 / 2 / 2** | — | 1（自身 attach） | 79/1 · 79/1 · 79/1（唯一空闲样本是启动前） |

- `churn`：**0 次崩溃、0 次 `-shm` 尺寸变化**（观察者看到的 29 次尺寸变化全部是 `-wal`）。B 的 ~590 次 open 里一次都没有截断。
- `churn_no_victim` 里 B 的 2–3 次截断**全部发生在 W 完成 attach 之前**：时序证据（示例）
  B 截断 @1789876458.090/458.191 < W 的 `ftruncate` @458.289；锁采样显示启动瞬间 DMS 空闲（free=1），随后 79 个样本全被持有。
- `control` run3 的 B 抢到 first opener（B 1 次截断、A 0 次）→ 说明 first-opener 是**启动竞态**，与"每轮重连"无关。

## 3. 实验 3：归因（谁、哪条路径、哪个偏移）

三条独立证据链：LD_PRELOAD 按 pid 记账、B 自己 open 前后的 `stat`、观察者时间线。

- `no_rival`（B 是唯一附着者）：`pid=B ftruncate64 /tmp/.../live.db-shm size=3` × 60，`open(-shm)` × 60 → **一次 open 一次截断**，同 inode；观察者 5 ms 轮询只捕捉到 2/60 次（32768→3→32768）→ **不能用 stat 轮询做计数，必须用 shim**。
- `writer_gone_churn`：W 在 t≈1.6 s **干净 close**，UNIX VFS 随即 `unlink -shm` 与 `unlink -wal`（shim 记录 pid=W 的两条 unlink）；此后 B 的 51 次 open 都在重建的新文件上截断（无受害者）。
- **`mode=ro` 读者 close 从不 unlink `-shm`**：churn 模式 ~590 次 close，0 次 unlink（与 task-3 e1 一致）。删 `-shm`/`-wal` 的是**写者**的干净关闭。
- 故障偏移实测（`SHM_FATAL_PROBE=1`，`truncate3_reader`）：
  `fatal signal=7 si_addr=0x… mapping=0x…-0x… perms=rw-s file=/tmp/shm_trigger/truncate3_reader/live.db-shm file_offset=4096`
  → 读者踩的是 32768 B 映射的**第二页首字节**。

### 截断尺寸二分（缓存读连接 + 外部就地截断）

| 截断到 | 0 | **3** | 136 | 512 | 2048 | 3000 | 3072 | 4000 | 4096 | 8192 | 16384 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 读者结果 | **SIGBUS** | **SIGBUS** | 存活 | 存活 | 存活 | 存活 | 存活 | 存活 | 存活 | 存活 | 存活 |

- 阈值正好是 `WALINDEX_HDR_SIZE`：`sizeof(WalIndexHdr)*2 + sizeof(WalCkptInfo) = 48*2+40 = 136`（`wal.c:474`，3.51.1）。
  截断 ≥136 时 wal-index 头仍然完整 → 读者按缓存头正常读，只碰 0 页；截断到 0/3 时头被清零 → 读者走"头无效"重建路径并触碰 **offset 4096** → 该页已被截断 → SIGBUS。
- 写者同样是受害者：`truncate3_writer`（外部截断到 3，W 每 200 ms commit）→ W 在 t≈1.06 s SIGBUS。

## 4. 实验 4：线上只读观察（420 s，18 个 sidecar 文件）

观察对象 `/home/pinky/xwechat_files/wxid_wiy0fwbyngne22_4781/db_storage/message/`（**只 stat / inotify / /proc/locks**）。

| 指标 | 实测 |
|---|---|
| `-shm` 文件数 / 尺寸 | 9 个：8×32768 B，`message_fts.db-shm` 98304 B（3 个 region）（另有 9 个 kvdb） |
| `-shm` **size 变化** | **0**（0 次 size 0/3 命中） |
| `-shm` **inode 变化** | **0** |
| `-shm` 上的 inotify | 每个 `-shm` 恰好 2 次 `IN_CLOSE_WRITE`（SQLite 以可写方式打开后关闭）；每个 `-shm` mtime 变动 2 次 → 头部/read-mark 被写过，但**尺寸与 inode 不变** |
| 全目录 inotify | 1348 事件：1273 `IN_MODIFY`（绝大多数是 `-wal` 写入）+ 75 `IN_CLOSE_WRITE`；`message_0.db-wal` 稳定在 4 MiB（WeChat 在 4 MiB 处 checkpoint） |
| `/proc/locks` | WeChat pid 367 对 8 个 `-shm` 持续持有 **POSIX READ 锁 @ offset 128（DMS 字节** = `UNIX_SHM_BASE+SQLITE_SHM_NLOCK = (22+8)*4+8 = 128`，`os_unix.c` 3.51.1 `:4596-4597`**）**，419 个采样中前 197 个持有，之后释放（[]）——**释放过程中没有任何 `-shm` size/inode/unlink 变化** |

结论：**线上窗口内没有任何 `-shm` 截断/重建/缩容**；WeChat 自己对 shm 的动作只有头部/read-mark 写入和连接 attach/detach，检查点发生在 `-wal` 上。
限制：5 ms stat 轮询可能漏掉亚毫秒的"截断→重建"窗口（§3 已证明 stat 轮询会漏 58/60）；本窗口内无消息流量，不代表高峰期的行为。

## 5. 机制（实测 vs 推断分开）

**实测**
- M1 `unixLockSharedMemory` 的 first-opener 路径被真实触发：唯一附着者每次 open 都会 `ftruncate(-shm, 3)`（`no_rival` 60/60；源码注释与 `robust_ftruncate(pShmNode->hShm, 3)` 位于 `os_unix.c` 3.51.1 的 `unixLockSharedMemory()`）。
- M2 只要有**任何一个其他连接**附着，DMS 字节被 `F_GETLK` 看到 → 不截断（`churn` 0/590；`control` 0/3）。
- M3 `mode=ro` 读者 close 不 unlink `-shm`/`-wal`（0/590）；**写者干净 close 会 unlink 两者**（1 次观测）。
- M4 同 inode 截断到 ≤3 B → 映射持有者 SIGBUS，故障偏移 **4096**；截断到 ≥136 B（= `WALINDEX_HDR_SIZE`）→ 存活。写者与缓存读者同样受害。
- M5 线上 420 s：`-shm` 无 size/inode 变化；WeChat 持 DMS 锁并可释放而不动文件。

**推断（未直接观测）**
- I1 生产里"谁"就地截断 `-shm` 仍未确定。已被实测排除：我们的读者 churn（M2/M3）、WeChat 的正常运行行为（M5）。剩余候选：
  (a) 非 SQLite 参与者对 sidecar 做 **原地重写**（`O_TRUNC`/copy-over-existing：备份/还原脚本、宿主侧工具、WeChat 自身的文件搬运/迁移分支）；
  (b) **持有映射但没有 DMS 锁**的进程——SQLite 只在 fork 继承映射等非标准路径下会出现；本次未构造复现；
  (c) 不同 SQLite 构建/VFS（例如 `SQLITE_SHM_DIRECTORY`、`unix-excl`）或文件系统语义差异（本机全在 ext4）。
- I2 "为什么截断到 3 会死而 4096 不会"的机制解释：头损坏把读者推进重建路径，该路径第一次触碰 wal-index 页 1（offset 4096）；头完整时按缓存头只在页 0 活动。故障偏移是实测，路径归因是推断。
- I3 每 2 s 重连的真实代价仍然是"attach 面 ×100"（task-3 实测 101 vs 1 次 `mmap(-shm)`/100 轮询），以及启动竞态窗口（`churn_no_victim` 里 B 抢到 first opener 的 2–3 次），但**不构成 SIGBUS 触发条件**。

## 6. 修订后的缓解排序（相对 task-3 的变化已标注）

| 新排名 | 措施 | 成本 | 收益 | 现状 / 变化 |
|---|---|---|---|---|
| **1** | **检测 + 进程监督**（识别退出信号 7/11 → 自动重启 + 告警） | 小 | SIGBUS 在 C 层瞬间致命、Python 无法捕获（实测 4 次），且触发点仍未找到 → 这是唯一稳健的兜底 | **缺**；`compose.yaml:41 restart: unless-stopped` 只覆盖容器退出。**从 task-3 的第 3 位升到第 1 位**（因为触发点不再被认为可由缓存连接消除） |
| **2** | **读副本（copy-then-read）** | 每次数十 ms 拷贝（估算）+ 一致性窗口 | 唯一能免疫的形态：读自己的文件、不被他人就地截断 | 缺（仅 `docs/db-access/00-context.md §6` 有规则）。适合周期性/离线分析，不适合 2 s 轮询 |
| **3** | **缓存长连接 + `st_dev/st_ino` 检查**（已实施） | 0 | attach 面 101→1 次/100 轮询、修掉 `.db` 换 inode 陈旧读（task-3 d1） | **已有**：`linux_bot.py:1884/1916/1930/1948/1954/1977`。**必须下调其宣称**：它不消除 SIGBUS（本次 M4 + task-3 e5）。建议改写 `linux_bot.py:1987` 的注释——"reattach 是 SIGBUS 的来源，因为微信同时重置 WAL"这一因果表述已被本次实验否定，应改为"减少 attach 次数与陈旧文件风险" |
| **4** | **sidecar 尺寸/身份预检（新增建议）** | 每轮 1 次 `stat`（µs） | 命中 M4 的确切条件：被截断的 `-shm` 在 `st_size` 上可见（3 vs 32768，或非 32768 倍数）。发现异常就 drop+reopen，而不是继续用失效映射读 | **缺**。实现点：`linux_bot.py` `_connection()`（`_file_identity` 旁）或 `check_new_messages()`（`:1977`）——比对 `db_path + '-shm'/-wal'` 的 size/inode；**有 TOCTOU 残留窗口**，是概率性降低而非消除 |
| 5 | 不持读事务 / 不留游标 | 0 | 已有：`linux_bot.py:1932/1934-1935/1961` | 保持 |
| 6 | 读者永不 checkpoint/写 | 0 | 已有（`mode=ro` + `query_only`） | 保持 |
| 7 | 降低轮询频率 | 0 | 边际（attach 次数已由 rank 3 从 101 降到 1） | `linux_service.py:211` |

**给后续追查的一句话**：要定位生产触发者，需要在真库侧做 `fanotify`/`bpf` 级的 `-shm` **写入/截断来源**观测（含是哪个 pid/进程树），或检查是否存在把 `db_storage` 整目录 copy-over/还原的脚本；本次已把这些可能性之外的两大候选（我们的 churn、WeChat 正常运行）排除。

## 7. 限制

1. 合成库（400 行、单 region shm）与真库（62.9 MB、`message_fts.db-shm` 为 3 region）规模不同；`-shm` 的映射/页面语义一致，但真库的 wal-index 访问偏移更大，命中"页 1 已截断"的概率只会更高。
2. 观察窗口 420 s 且消息流量低；`IN_MODIFY` 计数主要来自 `-wal`。
3. `SHM_FATAL_PROBE` 与 `faulthandler` 不能同时生效（后者覆盖前者）：探针模式下 `A.stderr` 为空、证据在 trace 文件里。
4. 5 ms stat 轮询漏报率高（2/60），所有截断计数以 LD_PRELOAD 记录为准。
5. 未复现"持有映射但无 DMS 锁"的进程（fork 继承映射）路径，故 I1(b) 仍属未验证候选。
