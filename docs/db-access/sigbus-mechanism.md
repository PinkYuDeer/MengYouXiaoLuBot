# 活库读取的 SIGBUS 机制：最小复现、解释与缓解

> 任务：`task-3`（sigbus-analyst）· 写入域：`.runtime/sigbus/`、本文件
> 实验环境：WSL2 Ubuntu-24.04，kernel `6.6.114.1-microsoft-standard-WSL2`，ext4 (`/dev/sdf`)
> 驱动：`/tmp/dbprobe/venv` = Python 3.12.3 + sqlcipher3-binary 0.6.0（SQLCipher 4.12.0 community / SQLite 3.51.1）
> **全部实验只使用 /tmp 下的一次性合成库（随机 raw key、`journal_mode=WAL`），从未打开线上微信库。**
> 行号对应写作时的工作区版本（`linux_bot.py` 正在被并行编辑，函数名可作稳定锚点）。

## 0. 结论摘要

1. **SIGBUS 的唯一触发形式（实测）**：读者仍持有 `-shm` 映射时，该 `-shm` **inode 被就地截断（truncate）**。
   截断到 0 → 读者 100% 死：`SIGBUS`(7)、shell `$? = 135`、`faulthandler` 栈落在 `sqlcipher3._sqlite3` 内。
2. **不触发 SIGBUS（实测）**：`-shm` unlink+重建（换 inode）、`-wal` 截断为 0、`-wal` unlink+重建、
   `.db` 原地截断为 0、`.db` 换 inode（`os.replace`）——全都不崩，只会出现**陈旧读**或静默成功。
   原因：实测 WAL 读连接**只 mmap `-shm`**（32768 B，`rw-s`），`.db` / `-wal` 从不映射（`PRAGMA mmap_size = 0`）。
3. **每 2 秒关闭重连不是 SIGBUS 的根因，但是放大器（实测+推断分开见 §4）**：
   100 次轮询里，缓存连接只做 **1 次** `-shm` mmap；重连模式做 **101 次** `-shm` mmap、101 次 `open(-shm/-wal/.db)`，
   单次轮询耗时 **0.10 ms vs 0.0034 ms（≈30×）**。竞态复现（e4）中，重连读者的 SIGBUS 栈落在
   **attach 过程内**（`connect_read`），而缓存读者的栈落在查询内（`one_read`）——两者都会死，但重连把
   "脆弱时刻"乘上了 attach 次数。
4. **一个反直觉的实测结果**：把 `-shm` 截断为 1 页（4096 B）甚至 16 KiB 都**没有**崩（1502 帧的 WAL 也一样）——
   只有截断到 0（映射首字节即越界）必崩。见 §7 限制说明。

## 1. 方法与可复现命令

每个场景都在 `/tmp/sigbus/<场景>/` 新建一次性 SQLCipher 库（随机 96-hex raw key，绝不打印；
`journal_mode=WAL`；默认 400 行，大 WAL 变体 30 万行 ≈1502 帧），fork 出一个读者子进程：

- `cached`：一条长生命 `mode=ro` 连接（`cached_statements=0`、`query_only=ON`，与生产同形），每 50 ms 读一次；
- `reopen`：每轮 `connect → query → close`（旧生产行为）；
- `hold`：`BEGIN` + 半消费游标，长期停在读事务里。

父进程（或独立 fork 的进攻进程）在同一时刻施加**一个**文件系统事件；`os.waitpid` 记录退出信号，
读者内 `faulthandler.enable()` 记录致命栈，每次读的结果写 JSONL。`/tmp` 每个场景开跑前清空。

```bash
# 全矩阵（17 场景，约 25 s；结果写 .runtime/sigbus/results/matrix.json）
wsl -d Ubuntu-24.04 -- /tmp/dbprobe/venv/bin/python \
  /mnt/c/Users/pinky/Desktop/WorkSpace/0-local/ai/codex/wechat/.runtime/sigbus/wsl_sigbus_matrix.py --all

# 映射事实探针：哪些文件被 mmap、保护位、长度
wsl -d Ubuntu-24.04 -- /tmp/dbprobe/venv/bin/python \
  /mnt/c/Users/pinky/Desktop/WorkSpace/0-local/ai/codex/wechat/.runtime/sigbus/wsl_mmap_probe.py

# attach 成本 / 系统调用计数（编译 LD_PRELOAD shim，缓存 vs 重连各 100 次轮询）
wsl -d Ubuntu-24.04 -- bash \
  /mnt/c/Users/pinky/Desktop/WorkSpace/0-local/ai/codex/wechat/.runtime/sigbus/run_attach_cost.sh

# shell 级信号证据（必须用脚本文件，内联 -c 会被 PowerShell 吃掉 $?）
wsl -d Ubuntu-24.04 -- bash \
  /mnt/c/Users/pinky/Desktop/WorkSpace/0-local/ai/codex/wechat/.runtime/sigbus/run_shell_signal.sh
```

脚本清单：`wsl_mmap_probe.py`（映射探针）、`wsl_sigbus_matrix.py`（17 场景矩阵 + `--probe-reader`）、
`wsl_attach_cost.py` + `shmtrace.c` + `run_attach_cost.sh`（系统调用计数）、
`wsl_sigbus_shell.py` + `run_shell_signal.sh`（shell 退出码 135）。
原始证据：`.runtime/sigbus/results/matrix.json`、`results/<场景>/reader.jsonl`、`reader.stderr`、`results/attach_cost.json`。

## 2. 映射事实（实测，来自 `wsl_mmap_probe.py`）

| 事实 | 实测值 |
|---|---|
| `PRAGMA mmap_size`（sqlcipher3 默认） | `0` → 主库文件**不映射** |
| 进程中唯一被映射的库文件 | `xxx.db-shm`，`offset=0`、`length=32768`、perms `rw-s`（`MAP_SHARED` + `PROT_READ\|PROT_WRITE`） |
| `.db` / `-wal` 是否出现在 `/proc/self/maps` | 从不（整个实验阶段均无） |
| `wal_checkpoint(TRUNCATE)` 后 | `-wal` 24752 → 0 B（同 inode），`-shm` 仍 32768 B |
| WAL 增长 4 倍（28872 B）后 | `-shm` 仍 32768 B（单 region，未增长） |
| shm region 大小 | 32768 B = SQLite 的 `WALINDEX_PGSZ`；与源码 `unixShmMap` 的 `osMmap(..., MAP_SHARED, hShm, ...)` 一致 |

推论边界：`.db`/`-wal` 不映射，所以对它们的破坏**不可能**产生 SIGBUS（只能产生 I/O 错误或陈旧读）；
SIGBUS 只可能来自 `-shm`（本配置下），或未来有人打开 `PRAGMA mmap_size` 后的 `.db`。

## 3. 场景矩阵（17/17 实测）

信号列：`SIGBUS` 表示 `wifexited=false, wtermsig=7`；"存活"= 读者正常退出、逐次读返回正确行数。

| # | 场景 | 读者 | 施加的事件 | 结果（实测） |
|---|---|---|---|---|
| a | `a_checkpoint_idle` | cached | 写者 `wal_checkpoint(TRUNCATE)`，读者空闲 | **存活**，5 次读全部正确；`-wal` 24752→0、`.db` 4096→16384 |
| b | `b_checkpoint_in_read_txn` | cached（hold 事务+开游标） | 同上 | **存活**；checkpoint 返回 `[busy=1, 6, 6]`，`-wal` 保持 24752（被读者读事务挡住，无法 TRUNCATE） |
| c1 | `c1_shm_unlink_recreate` | cached | `unlink(-shm)` + 建空文件（**换 inode**） | **存活**，6 次读全对（旧映射指向已删除 inode，仍有效） |
| c2 | `c2_shm_truncate_zero` | cached | `truncate(-shm, 0)`（**同 inode**） | **SIGBUS 7**（shell 135）；栈：`one_read` → `sqlcipher3._sqlite3`；`Fatal Python error: Bus error` |
| c3 | `c3_shm_truncate_4k` | cached | `truncate(-shm, 4096)` | **存活**，6 次读全对（400 行小 WAL） |
| c3b | `c3b_shm_truncate_4k_bigwal` | cached | 同上，WAL ≈1502 帧 / 30 万行 | **存活**，8 次读全对（每次 `count(*)`=300000） |
| c3c | `c3c_shm_truncate_16k_bigwal` | cached | `truncate(-shm, 16384)`，WAL ≈1502 帧 | **存活**，8 次读全对 |
| c4 | `c4_wal_truncate_zero` | cached | `truncate(-wal, 0)`（同 inode，WAL 不映射） | **存活**，6 次读全对（`pread` 短路，无 SIGBUS） |
| c5 | `c5_wal_unlink_recreate` | cached | `unlink(-wal)` + 建空文件 | **存活**，6 次读全对 |
| d1 | `d1_db_path_replaced` | cached | checkpoint 后 `os.replace()` 换掉 `.db`（换 inode），并删旧 `-wal/-shm` | **存活**；缓存读者 8 次全部读到**旧库 400 行**；独立新进程读同一路径读到**新库 7 行**（`identity_changed=true`） |
| d2 | `d2_db_truncate_zero` | cached | `truncate(.db, 0)`（同 inode，不映射） | **存活**，6 次读全对（数据页在 SQLCipher 的堆缓存里；无 SIGBUS） |
| e1 | `e1_reopen_benign` | reopen（每轮 close/open） | 写者正常提交 6 行 | **存活**，21 次重连；行数 400→406 每步可见；`close()` 后 `-shm`/`-wal` **始终存在**（`shm_missing=0, wal_missing=0`）；单轮 0.032 ms |
| e2 | `e2_race_shm_churn_reopen` | reopen | 另一进程 `unlink+create -shm` ×120 | **存活**，33 次读 0 错误 |
| e3 | `e3_race_shm_churn_cached` | cached | 同上 ×120 | **存活**，33 次读 0 错误 |
| e4 | `e4_race_truncate_restore_reopen` | reopen | 进攻者 `truncate(-shm,0)`→`truncate(-shm,32768)` 循环 2.5 s（9290 轮） | **SIGBUS 7**；栈落在 **attach 内**（`connect_read` → `_sqlite3`） |
| e5 | `e5_race_truncate_restore_cached` | cached | 同上（9283 轮） | **SIGBUS 7**；栈落在**查询内**（`one_read` → `_sqlite3`） |
| f | `f_shm_truncate_restore_cached` | cached | 同 inode 截断到 0 后**立刻**恢复到 32768，再由独立新连接修复 wal-index | **存活**，33 次读全对（0 长度窗口太短没撞上；换 inode 的修复连接读到 400 行） |

shell 级证据（`run_shell_signal.sh`，单进程读者 + fork 进攻者）：

```
READY pid=8034 rows=400 shm_size=32768 attacker=8035 — truncating -shm while this reader polls
bash: ... 8034 Bus error (core dumped) /tmp/dbprobe/venv/bin/python wsl_sigbus_shell.py
SHELL_EXIT=135        # 128 + 7
```

attach 成本（`run_attach_cost.sh`，写者在**独立进程**，读者进程无其他连接；100 次轮询）：

| 指标 | cached | reopen |
|---|---|---|
| attach 次数 | 1 | 100 |
| `mmap(-shm)` / `munmap(-shm)` | 1 / 1（+1 为 keeper 启动） | **101 / 100** |
| `open(-shm)` / `open(-wal)` / `open(.db)` | 各 1（+1 keeper） | **各 101** |
| `ftruncate(-shm)` | 0 | **0**（SQLite 不截断 shm） |
| 单次轮询 mean / median | 0.0034 / 0.0027 ms | **0.1008 / 0.0924 ms（≈30×）** |

## 4. 机制：实测 vs 推断

**实测（本机、可重跑）**

- M1 WAL 只读连接唯一映射 `-shm`（32768 B，`rw-s`）；`.db`/`-wal` 不映射（`mmap_size=0`）。→ SIGBUS 只能由 `-shm` 承载。
- M2 同 inode 截断 `-shm` 到 0 ⇒ 下一次触碰映射即 SIGBUS（c2、e4、e5、shell 脚本四处独立复现）。
- M3 换 inode（unlink+create）不产生 SIGBUS，无论读者缓存与否（c1、e2、e3）；`-wal` 截断/替换、`.db` 截断/替换同样不崩（c4、c5、d2、d1）。
- M4 读者 `close()` **不会** unlink `-shm`/`-wal`（e1：21 次重连，missing=0）——所以"每 2 秒重连把 shm 删掉"这一猜想被否定。
- M5 重连把 attach 面（`open`+`mmap(-shm)`）从 1 次/100 轮询放大到 100 次/100 轮询（§3 表）；竞态下重连读者的 SIGBUS 死在 attach 代码路径内（e4）。
- M6 缓存读者在 `.db` 被换 inode 后继续返回**已删除 inode 的旧数据**（d1：400 行 vs 新连接 7 行）→ Lead 的 `st_dev/st_ino` 检查是必要的，而且是"读错数据"而非"崩溃"这一类故障的唯一防线。
- M7 读者持读事务时 `wal_checkpoint(TRUNCATE)` 只能返回 busy（b：`[1,6,6]`，`-wal` 不缩小）→ 读者不会因为自己的 checkpoint 触发截断；反过来，长期持读事务会钉住快照并阻止写者回收 WAL。

**推断（有源码/文档支撑，但未在本机生产链路上直接观测）**

- I1 SQLite 自己承认 shm 映射的 SIGBUS 风险：`unixShmMap()` 在扩展 `-shm` 时"向每个新页的最后一字节写 1 字节……以降低之后访问映射区时发生 SIGBUS 的概率"
  （`os_unix.c`，master，2026-09-20 取自 <https://sqlite.org/src/file/src/os_unix.c>；本机实际构建为 SQLite 3.51.1，映射长度 32768 与实测一致）。即"映射文件缩小后再访问"是 SQLite 已知故障模式。
- I2 `-shm` 被**就地截断**的可能来源（生产触发点，未证实）：
  (a) 任何进程用 `O_TRUNC` / copy-over-existing 方式重写 `-shm`（而非 rename/unlink）；
  (b) SQLite 自身在"第一个打开者"路径上会 `truncate -shm to 0 bytes` 再重新初始化
  （`unixLockSharedMemory()` 注释原文：*"In this case take an EXCLUSIVE lock on the DMS byte and truncate the \*-shm file to zero bytes in size"*）——
  正常被 fcntl DMS 锁保护，但一旦锁协议被绕过（复制目录、备份还原、WSL/宿主侧的清理脚本）就会与我们的映射冲突；
  (c) 微信自身轮转/重建 `-shm` 时若采用就地重写。
  **本机没有观测到 I2 任一分支**：attach 计数里 `ftruncate(-shm)=0`，微信写者（keeper）全程在锁上。这是本次分析最重要的未决项。
- I3 为什么 e5（缓存）与 e4（重连）都会死：SIGBUS 与"是否重连"无关，只与"截断发生时我们是否有映射且随后触碰越界页"有关。重连只改变**暴露时刻的数量与位置**（M5），不改变根因。
- I4 c3b/c3c 的部分截断不崩，有两种可能：(i) 该负载下读者剩余访问都在保留的前 4 KiB 内；(ii) SQLite 在首次 attach 后已把 wal-index 头/哈希以堆副本形式保存。
  本次实验**没有区分**这两种解释（见 §7）。

## 5. 缓解措施（按性价比排序；`file:line` 为工作区当前版本）

| 排名 | 措施 | 成本 | 收益 | 现状 |
|---|---|---|---|---|
| 1 | **读副本**：先 `cp db + wal` 到 /tmp 再以 `mode=ro` 读（工具包规则），彻底不持活库映射 | 每次分析数十 ms 量级拷贝（62.9 MB 库，估算）+ 一致性窗口 | 把 SIGBUS 概率降到 0（映射的是自己的文件）；代价是实时性/一致性 | **缺失**（项目直接读活库；仅 `docs/db-access/00-context.md §6` 要求"要开就先复制"。适合离线分析/取钥回填，不适合 2 s 轮询） |
| 2 | **缓存长连接 + 文件身份检查**（Lead 已实施） | 0（已实现） | 消除每轮 attach：实测 `-shm` mmap 101→1/100 轮询、单轮 0.10→0.0034 ms；顺带修正 `.db` 换 inode 后的陈旧读（d1） | **已有**：`linux_bot.py:1884` `_file_identity`、`:1916` 身份比对、`:1930` `?mode=ro`、`:1948` `_drop_connection`、`:1954` `_rotate_connection`、`:1977` `check_new_messages` |
| 3 | **进程监督 + 退出信号检测**（SIGBUS 不可在进程内捕获） | 小（wrapper/healthcheck） | 被 7/11 杀掉后自动重启并告警，避免"静默不采集" | **部分已有**：`compose.yaml:41 restart: unless-stopped` 只在容器退出时重启；缺少"识别 135/139 并计数告警"的逻辑。**最小改动**：在容器 entrypoint/启动脚本外加一层 supervisor（或 healthcheck 读取 `_native_message_connection_reopens`/`last_message_poll_at`），把 `WTERMSIG=7` 记入日志 |
| 4 | **绝不持读事务 / 不留未消费游标** | 0（已实现） | 避免钉住快照（Lead 实测 9→9→10）与阻止写者回收 WAL（b：checkpoint busy） | **已有**：`linux_bot.py:1932` `cached_statements=0`、`:1934-1935` `query_only`、`:1961` `execute_query` 的 `finally: cursor.close()` |
| 5 | **读者永不执行 checkpoint / 写操作** | 0（已实现） | 读者不产生 WAL/SHM 生命周期事件；`mode=ro` + `query_only` 双保险 | **已有**：`linux_bot.py:1930-1935`（`mode=ro`、`PRAGMA query_only=ON`）；实测 c4/b 证明 checkpoint 是写者行为 |
| 6 | **把 `-shm`/`-wal` 也纳入替换检测**（当前只查 `.db`） | 小（同一函数多 stat 两次） | 覆盖"`-wal`/`-shm` 被换 inode 但 `.db` 未换"的旋转形态；e1 实测 `close()` 不删 shm，风险低但成本极低 | **缺失**：`linux_bot.py:1916` 只比对 `_file_identity(db_path)`。最小改动：在 `_rotate_connection`/`_connection` 里对 `db_path-wal`/`-shm` 也记录身份，任一变化即 `_rotate_connection` |
| 7 | **降低轮询频率 / 合并 attach** | 0 | attach 次数线性下降（M5），N 个消息库 × 0.5 Hz → 更少脆弱时刻 | `linux_service.py:211 poll_interval=2.0`；`linux_bot.py:2153` inotify 优先、2 s 兜底。已经很低，收益有限 |

**若 SIGBUS 真的发生**：唯一可靠处置是"让进程死掉并被重启"——SIGBUS 发生在 `sqlcipher3._sqlite3` 的 C 代码里，
Python 层无法安全恢复（本次实测 4 次崩溃均无任何 Python 异常机会）。因此 ③ 的 supervisor/告警是必备项，
而不是"如果崩溃了就 finally 里重连"。

## 6. 项目现状速览

- **已有**：缓存长连接 + `st_dev/st_ino` 检查 + `mode=ro` + `query_only` + 无缓存语句/无悬挂游标 + 可恢复错误 drop-and-retry（`linux_bot.py:1961-1975`，错误白名单在上游 `linux_database_service.py:772-799`）。
- **缺失**：① 读副本策略未落到代码（只在文档里）；③ 崩溃检测/告警；⑥ `-wal`/`-shm` 身份检测。
- **最小改动（若只能改一处）**：给读者进程加"退出信号 7/11 检测 + 自动重启 + 计数告警"的 supervisor —— 因为其余六条都无法阻止 I2 那类就地截断，只能把故障从"静默停采"变成"自动恢复"。

## 7. 限制与未决

1. 全部结论来自 /tmp 合成 SQLCipher 库（同驱动、同 ext4、同 WAL/SHM 代码路径），**未在真实微信库上复现**（受任务硬约束）。真实库 62.9 MB / 46 表只影响 attach 的绝对耗时与 WAL 帧数，不改变映射模型（§2）。
2. 未确定生产环境里"谁"就地截断了 `-shm`（I2）；本次 17 个场景里没有任何一个能由微信侧的正常行为自动触发该截断。要定位它，需要在真库上做 `fanotify`/`inotify` 级别的 `-shm` 截断观测（属 Lead 的 live 权限范围）。
3. c3b/c3c 显示"截断到 1 页 / 16 KiB 不崩"，但没区分 I4 的两种解释；如需精确定位读者访问偏移，需要在真库上做 `perf`/页错误采样。
4. 竞态场景（e4/e5）是**人工加速**的（2.5 s 内约 9300 次截断），用于证明"两种模式都脆弱、重连脆弱在 attach 内"，不代表生产触发频率。
5. 只在 ext4 上验证；drvfs/网络文件系统/tmpfs 上 `MAP_SHARED` 的截断语义可能更激进（本机 `/dev/shm` 与数据目录均为 ext4，`compose.yaml:42 shm_size` 与本机制无关）。
