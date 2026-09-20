# 真机验证：长连接缓存读取 vs 线上微信 WAL（task-2）

> 作者：live-verify（task-2）。**只读验证**：未改动 `src/`、`tests/`、`config/`、`lib/`，
> 未重启微信，未触碰服务器。产物全部在 `.runtime/live_verify/`。
> 时间基线：2026-09-20 11:35–11:46（Asia/Shanghai），微信进程 PID 367（10:59:43 启动，两次运行期间未重启）。
> 原始数据：`.runtime/live_verify/results/live_verify_20260920_113651.json`（Run 1）、
> `.runtime/live_verify/results/live_verify_20260920_113958.json`（Run 2），逐轮明细见同名 `.jsonl`。

## 1. 结论（verdict）

**长连接缓存的 SQLCipher 读取器在真机微信库上保持新鲜：是（两次独立运行均通过全部判据）。**

| 判据 | Run 1 | Run 2 |
|---|---|---|
| 文件未被替换时缓存连接是否发生轮换 | 否（0/142 轮） | 否（0/294 轮） |
| 每轮「缓存读取器 vs 全新连接」逐表比对不一致次数 | 0 | 0（1 次竞态，重读后一致） |
| 结束时新开连接与缓存读取器是否完全一致 | 是（41/41 表） | 是（41/41 表） |
| sqlite3 错误 / 崩溃 / SIGBUS / IO 错误 | 0 | 0 |
| 缓存阶段该类的重连次数（`message_connection_reopens`） | 0 | 0 |

**与旧行为（每轮 drop + 重开）的对照**：模拟旧行为 30 轮，**30/30 轮**都发生了
「-shm/-wal 映射被释放 → 重新建立」，每轮 1 次 `connect`；重连后 `PRAGMA data_version`
一律回到新连接基线 **3**，而缓存连接在同一窗口内从 3 单调涨到 30/38。
也就是说，**每轮重连对新鲜度没有任何贡献**（缓存连接每轮都与全新连接一致），
它唯一确定的效果是把映射重建立次数从 0 拉到每轮 1 次。

汇总口径：两次运行合计 **436 次轮询**、**43 行新消息全部被缓存连接看到**、
**0 次缓存连接重连**、**0 次与全新连接不一致**、**0 次错误**。

旧行为对照的原始计数（同一实现、同一库、同一时刻口径）：

| 指标 | 缓存连接（Run 1 / Run 2） | 每轮 drop+reopen（Run 1 / Run 2） |
|---|---|---|
| 轮数 | 142 / 294 | 30 / 30 |
| 该类新建连接次数 | 0 / 0（仅 setup 各 1 次） | 30 / 30（= 1.0 次/轮） |
| `-shm` 映射被释放的次数 | 0 / 0（142/294 轮全程存在） | 30 / 30 |
| `-shm` 映射被重新建立的次数 | 0 / 0 | 30 / 30 |
| 重连后 `data_version` | 3 → 30 / 3 → 38（累积） | 恒为 3（新连接基线） |
| 纯重连（drop+open+key+首查）耗时 | — | mean 1.073 ms / 1.077 ms |
| 游标轮询耗时 | mean 1.402 / 1.414 ms | mean 1.659 / 1.633 ms |
| 每轮实际代价 | 游标查询 ≈ 1.4 ms | 重连 1.07 ms + 游标 1.6 ms ≈ 2.7 ms |

## 2. 被测对象与判据

被测的是 `src/wechat_group_stats/linux_bot.py` 里
`native_database_service_class(base)` 产出的 `NativeCurrentAccountDatabaseService`：
本任务用**真实类**（不是复制品），最小 fake 上游基类提供
`_driver=sqlcipher3`、`_connections`、`_keys`、`_lock`、`_table_sequences`、
`_message_tables`、`_drop_connection`、`_is_recoverable_database_error`、`get_status`、
`check_new_messages`；其中 `check_new_messages`/`_fetch_new_rows` 的游标与 SQL 与上游
`lib/wechat-ai/.../linux_database_service.py` 逐行对齐
（`_table_sequences[(db, table)]`、`where local_id > ? order by local_id asc limit 100`、
`select` 的 17 列与 `normalize` 尾部追加 `str(db_path)`）。

被测路径的安全约束（探针自身核对过，见 §6.1）：

- 线上库只以 `mode=ro` + `PRAGMA query_only=ON` + autocommit（`isolation_level=None`、
  `cached_statements=0`）打开；`message_0.db` 的 fd 为 `O_RDONLY`，
  `-wal`/`-shm` 为 `O_RDWR`（SQLite 规定 WAL 读也必须写 shm，与 Lead 早期实测一致）；
- 密钥在进程内从凭据文件读取并做 page-1 HMAC 校验后才使用，**从不打印/落盘**；
  报告中只有「命中/校验通过/条数」。

仪器化（都在探针进程内，不改仓库）：

1. 包装 `sqlcipher3.connect`，按调用栈区分**被测类的连接**与**探针对照连接**，逐次计数；
2. 每轮解析 `/proc/self/fd` + `/proc/self/fdinfo`，记录 db/-wal/-shm 的 fd、打开标志、inode；
3. 每轮同时读 `PRAGMA data_version`、41 张 `Msg_*` 表的 `count(*)` 与 `max(local_id)`；
4. 每轮新开一条连接做**新鲜度对照**（读完即关），与缓存读取器逐表比对；
5. `faulthandler` + SIGBUS/SIGSEGV/SIGABRT 处理器；逐轮 JSONL 落盘，进程若被杀仍留有现场。

运行阶段：`cached`（缓存读取器，1 s 一轮）→ `rotate`（模拟旧行为：每轮先
`_drop_connection` 再轮询）→ `final`（缓存 vs 全新连接终检 + 连续 5 次新开连接采样）。

## 3. 环境与基线事实

| 项 | 值 |
|---|---|
| 宿主 | WSL2 `Ubuntu-24.04`，kernel 6.6.114.1-microsoft-standard-WSL2，32 vCPU |
| 微信 | 4.1.13.9（`/opt/wechat/wechat` 180,921,568 B），PID 367，运行期内未重启 |
| 数据根 | `/home/pinky/xwechat_files/wxid_wiy0fwbyngne22_4781/db_storage` |
| 目标库 | `message/message_0.db`，62,914,560 B；`-wal` 4,194,304 B；`-shm` 32,768 B |
| PRAGMA | `journal_mode=wal`、`page_size=4096`、`schema_version=210` |
| 表 | 共 46 张，其中 **41 张 `Msg_*`** 消息表（本次统计口径） |
| 行数基线 | Run 1 开始 94,008 行；Run 2 开始 94,034 行；Run 2 结束 94,058 行 |
| 驱动 | `sqlcipher3` (sqlcipher3-binary) SQLCipher 2.6.0 / SQLite 3.51.1，Python 3.12.3 |
| 密钥来源 | `/home/pinky/wx/db-credentials.txt` 中 `message/message_0.db` 条目（第 13 条），page-1 HMAC 校验通过；toolkit 副本含 19 条，可互为备份 |

## 4. Run 1（规格字面：≥20 新行即停）

`2026-09-20 11:36:51 → 11:39:48`。缓存阶段 **145.41 s / 142 轮**，
行数 **94,008 → 94,028（+20）**，游标新行 **20**，`data_version` **3 → 30**（单调，无回落），
该类在缓存阶段新建连接 **0**（仅 setup 时 1 条），
`message_connection_reopens=0`，连接对象变化 0 次，`-shm` fd 集合变化 0 次，
与全新连接逐表差异 **0** 次，错误 **0**。

耗时：缓存游标轮询 mean **1.402 ms** / max 2.122 ms；41 表全量快照 mean **5.22 ms**；
新开连接+全量快照 mean **8.844 ms**。

出现新行的轮（其余轮行数、`data_version` 不变且照样与全新连接一致）：

| 轮 | t s | 时刻 | 行数 | Δ行 | data_version | 游标新行 | 与全新连接一致 |
|---|---|---|---|---|---|---|---|
| 2 | 2.02 | 11:36:53 | 94009 | 1 | 4 | 1 | 是 |
| 6 | 6.11 | 11:36:57 | 94010 | 1 | 5 | 1 | 是 |
| 9 | 9.17 | 11:37:00 | 94011 | 1 | 6 | 1 | 是 |
| 11 | 11.25 | 11:37:02 | 94012 | 1 | 7 | 1 | 是 |
| 13 | 13.31 | 11:37:04 | 94013 | 1 | 8 | 1 | 是 |
| 17 | 17.40 | 11:37:08 | 94014 | 1 | 10 | 1 | 是 |
| 20 | 20.47 | 11:37:11 | 94015 | 1 | 11 | 1 | 是 |
| 25 | 25.57 | 11:37:16 | 94016 | 1 | 12 | 1 | 是 |
| 39 | 39.91 | 11:37:31 | 94017 | 1 | 14 | 1 | 是 |
| 47 | 48.09 | 11:37:39 | 94018 | 1 | 15 | 1 | 是 |
| 53 | 54.26 | 11:37:45 | 94019 | 1 | 17 | 1 | 是 |
| 58 | 59.36 | 11:37:50 | 94020 | 1 | 18 | 1 | 是 |
| 70 | 71.63 | 11:38:02 | 94021 | 1 | 20 | 1 | 是 |
| 79 | 80.85 | 11:38:12 | 94022 | 1 | 21 | 1 | 是 |
| 104 | 106.45 | 11:38:37 | 94023 | 1 | 23 | 1 | 是 |
| 106 | 108.50 | 11:38:39 | 94024 | 1 | 24 | 1 | 是 |
| 119 | 121.84 | 11:38:53 | 94025 | 1 | 26 | 1 | 是 |
| 135 | 138.23 | 11:39:09 | 94026 | 1 | 28 | 1 | 是 |
| 137 | 140.28 | 11:39:11 | 94027 | 1 | 29 | 1 | 是 |
| 142 | 145.39 | 11:39:16 | 94028 | 1 | 30 | 1 | 是 |

`data_version` 轨迹（游程压缩；完整 142 个值在 JSON 的
`cached.data_version_trajectory`，逐轮 md 表在 `results/per_poll_20260920_113651.md`）：

```
3(轮1) → 4(2-5) → 5(6-8) → 6(9-10) → 7(11-12) → 8(13-15) → 9(16) → 10(17-19) → 11(20-24)
→ 12(25-26) → 13(27-38) → 14(39-46) → 15(47-48) → 16(49-52) → 17(53-57) → 18(58-62)
→ 19(63-69) → 20(70-78) → 21(79) → 22(80-103) → 23(104-105) → 24(106-113) → 25(114-118)
→ 26(119-128) → 27(129-134) → 28(135-136) → 29(137-141) → 30(142)
```

终检：缓存 94,034 行 == 全新连接 94,034 行，**41/41 表 count+max(local_id) 完全相同**；
连续 5 次新开连接的 `data_version` 采样 `[3,3,3,3,3]`。

## 5. Run 2（强制跑满 300 s）

`2026-09-20 11:39:58 → 11:45:31`。缓存阶段 **301.02 s / 294 轮**，
行数 **94,034 → 94,057（+23）**，游标新行 **23**，`data_version` **3 → 38**（单调），
缓存阶段新建连接 **0**，`message_connection_reopens=0`，连接对象变化 0 次，
`-shm` fd 集合变化 0 次，与全新连接**不一致 0 次**，错误 **0**。

耗时：游标轮询 mean **1.414 ms** / max 10.178 ms；41 表快照 mean **5.122 ms** / max 43.0 ms
（最大值出现在第 88 轮，同一轮新开连接耗时也升到 ~10 ms，属系统抖动，非错误）；
新开连接+快照 mean **8.97 ms**。

**唯一一次竞态（第 132 轮）**：缓存快照读到 94,043 时，微信在两次读之间提交了 1 行；
对照的全新连接读到 94,044。探针随即用缓存连接重读，得到 94,044 并与对照完全一致
（记录 `agreement_note=converged-after-retry`，`fresh_agreement_failures=0`）。
这恰好是「缓存连接会看到最新提交」的直接证据，而不是陈旧。

事件轮（含该竞态轮）：

| 轮 | t s | 时刻 | 行数 | Δ行 | data_version | 游标新行 | 与全新连接一致 | 备注 |
|---|---|---|---|---|---|---|---|---|
| 10 | 10.21 | 11:40:09 | 94035 | 1 | 4 | 1 | 是 | |
| 16 | 16.35 | 11:40:15 | 94036 | 1 | 5 | 1 | 是 | |
| 22 | 22.51 | 11:40:21 | 94037 | 1 | 7 | 1 | 是 | |
| 57 | 58.33 | 11:40:57 | 94038 | 1 | 9 | 1 | 是 | |
| 67 | 68.55 | 11:41:07 | 94039 | 1 | 10 | 1 | 是 | |
| 88 | 90.01 | 11:41:28 | 94040 | 1 | 11 | 1 | 是 | 该轮耗时抖动 |
| 89 | 91.08 | 11:41:29 | 94041 | 1 | 12 | 1 | 是 | |
| 127 | 129.98 | 11:42:08 | 94042 | 1 | 14 | 1 | 是 | |
| 131 | 134.07 | 11:42:13 | 94043 | 1 | 15 | 1 | 是 | |
| 132 | 135.09 | 11:42:14 | 94043→94044 | 0 | 15→17 | 0 | 是 | 竞态；重读后一致 |
| 133 | 136.12 | 11:42:15 | 94045 | 1 | 18 | 2 | 是 | 一次补齐 2 行 |
| 138 | 141.23 | 11:42:20 | 94046 | 1 | 20 | 1 | 是 | |
| 139 | 142.26 | 11:42:21 | 94047 | 1 | 21 | 1 | 是 | |
| 142 | 145.32 | 11:42:24 | 94048 | 1 | 22 | 1 | 是 | |
| 149 | 152.47 | 11:42:31 | 94049 | 1 | 24 | 1 | 是 | |
| 150 | 153.49 | 11:42:32 | 94051 | 2 | 25 | 2 | 是 | |
| 162 | 165.78 | 11:42:44 | 94052 | 1 | 27 | 1 | 是 | |
| 191 | 195.41 | 11:43:14 | 94053 | 1 | 30 | 1 | 是 | |
| 228 | 233.35 | 11:43:52 | 94054 | 1 | 32 | 1 | 是 | |
| 233 | 238.46 | 11:43:57 | 94055 | 1 | 33 | 1 | 是 | |
| 266 | 272.32 | 11:44:31 | 94056 | 1 | 35 | 1 | 是 | |
| 284 | 290.75 | 11:44:49 | 94057 | 1 | 37 | 1 | 是 | |

稳态片段（第 174–183 轮，连续 10 轮无变化；证明轮询在「无事发生」时也保持同一连接与同一映射）：

| 轮 | t s | 行数 | data_version | 缓存快照 ms | 游标轮询 ms |
|---|---|---|---|---|---|
| 174 | 178.03 | 94052 | 28 | 4.82 | 1.22 |
| 175 | 179.05 | 94052 | 28 | 4.48 | 1.31 |
| 176 | 180.07 | 94052 | 28 | 4.38 | 1.24 |
| 177 | 181.09 | 94052 | 28 | 4.38 | 1.22 |
| 178 | 182.11 | 94052 | 28 | 4.66 | 1.26 |
| 179 | 183.13 | 94052 | 28 | 4.82 | 1.22 |
| 180 | 184.15 | 94052 | 28 | 4.47 | 1.18 |
| 181 | 185.17 | 94052 | 28 | 4.68 | 1.20 |
| 182 | 186.20 | 94052 | 28 | 4.89 | 1.19 |
| 183 | 187.25 | 94052 | 28 | 4.65 | 1.23 |

`data_version` 轨迹（游程压缩；完整 294 个值在 JSON，逐轮表在
`results/per_poll_20260920_113958.md`）：

```
3(轮1-9) → 4(10-15) → 5(16-19) → 6(20-21) → 7(22-31) → 8(32-56) → 9(57-66) → 10(67-87)
→ 11(88) → 12(89-96) → 13(97-126) → 14(127-130) → 15(131) → 17(132，两次提交) → 18(133-136)
→ 19(137) → 20(138) → 21(139-141) → 22(142-147) → 23(148) → 24(149) → 25(150-158)
→ 26(159-161) → 27(162-171) → 28(172-186) → 29(187-190) → 30(191-196) → 31(197-227)
→ 32(228-232) → 33(233-236) → 34(237-265) → 35(266-275) → 36(276-283) → 37(284-293)
→ 38(294)
```

终检：缓存 94,058 行 == 全新连接 94,058 行，41/41 表完全相同，5 次新开连接 `data_version`
采样 `[3,3,3,3,3]`。

> 说明：两次运行里 `final.cached_data_version` 显示 3，是因为 `final` 紧随 `rotate`
> 阶段——此时「缓存」连接本身就是 rotate 阶段最后一次重开的连接，其 `data_version`
> 自然是新连接基线；缓存连接**累积**的语义由 §6.2 的专项对照给出（3 → 5，同时新开连接始终 3）。

## 6. 专项对照

### 6.1 一个 `mode=ro` 连接打开哪些文件、是否泄漏（`connection_probe.py`）

| 阶段 | db fd | -wal fd | -shm fd |
|---|---|---|---|
| 打开+key+查询后 | 1 个 `O_RDONLY`（flags `02500000`） | 1 个 `O_RDWR`（`02500002`） | 1 个 `O_RDWR`（`02500002`） |
| `close()` 后 | 0 | 0 | 0（回到进程基线） |

连续 **20 次** open→query→close，每次 close 后数据库相关 fd 数都是 **0**（无泄漏）。

**为什么主探针里看到 2 个 db fd**（`fd_diagnose.py`，逐步归因）：缓存连接单独存在时是
`db=1/-wal=1/-shm=1`；一旦**再开第二条连接**（本探针每轮的新鲜度对照连接）并关闭，
SQLite 会让这条长期连接**额外长期持有**一个 `O_RDONLY` 的 db fd（`db=[3,6]`），
但 `-wal`/`-shm` 仍各只有 1 个、且 142 轮全程不变；被 `_drop_connection` 关闭后所有 fd 归 0。
也就是说：`-shm`/`-wal` 的映射在缓存阶段**只建立一次**，第二个 db fd 是 SQLite 只读 WAL
协议的读锁 fd，与「每轮重连重新映射」无关。

### 6.2 `PRAGMA data_version`：缓存连接累积 vs 新开连接归零（同一时刻并列采样 30 s）

| 采样 | 1-13 s | 14-23 s | 24-30 s | 结论 |
|---|---|---|---|---|
| 缓存连接 | 3 | 4 | 5 | 外部提交逐次累加（单调） |
| 全新连接（每秒新开一次） | 3 | 3 | 3 | 每次都是新连接基线，从不累加 |

30 个采样点里两种读法的行数**每点都相同**（94,058 → 94,060），即：新开连接并没有
比缓存连接多看到任何东西；它得到的只是「归零的计数器」。这直接反驳了旧注释
「必须每轮重开才能刷新跨进程快照」。

### 6.3 文件被替换时是否重开（`replacement_check.py`，合成库 + 真实驱动）

线上不允许替换真机文件，故用两个**临时合成 SQLCipher 库**（随机 throwaway key，非真机 key、
非真机数据）做正向对照：

| 步骤 | 观测 |
|---|---|
| 不替换、连读两次 | 同一连接对象，0 次轮换 |
| `os.replace` 换成另一个文件（真实 inode 变化 `(2128,171445)→(2128,171452)`） | 新连接对象，`message_connection_reopens=1`，读到新文件内容（`first` → `second`） |

与 Lead 用 `tests/test_linux_bot.py`（POSIX 分支）得到的行为一致，但这里走的是**真实
sqlcipher3 驱动 + Linux 真实 rename**。

## 7. 无法证明 / 未覆盖（诚实边界）

1. **没有观测到 SIGBUS/段错误**（两次运行 + 三个探针全程 0 次）。因此本报告证明的是
   「每轮重连带来的映射重建被消除了（30/30 → 0）」这一**机制性事实**，不是
   「不会再有 SIGBUS」——要证明后者需要先有可复现的故障，那是 sigbus-analyst 的任务。
2. **没有遇到微信替换/重置 `message_0.db` 的事件**：两次运行中 db 的 `(st_dev,st_ino)`
   全程不变（`(2128,171231)`），`-wal` 稳定 4,194,304 B、`-shm` 32,768 B。所以
   「替换发生时旧 inode 不会被继续服务」只在 §6.3 的合成库上验证；
   Lead 另发现「只替换 db 不替换 sidecar 会让旧 WAL 帧重放到新文件」，本探针未覆盖该组合。
3. **只验证了 `message/message_0.db`**：`biz_message_0.db`、`media_0.db`、`session.db`、
   `contact.db` 未做同等长测（缓存逻辑对所有消息库同路径，但没有逐一实测）。
4. **fake 上游不等于上游本体**：`check_new_messages` 的游标/SQL/异常面按上游逐行对齐，
   但没有跑真正的 `wechat_ai_bot.LinuxDatabaseService`（其依赖树未安装）。
   插件层、`NativeWalMessageService` 的 inotify 循环不在本次验证范围。
5. **轮询开销是「行数快照」口径**：为了严格比对，每轮额外读了 41 张表的 `count+max`；
   真实 bot 每轮只做游标查询（mean 1.4 ms）。新开连接的成本（mean ≈ 1.1 ms/库）
   在生产里是「每轮 × 消息库数」，本报告口径为单库。
6. **一次竞态轮需要重读**（294 轮中的 1 轮）：这是「两次读之间微信提交」的正常竞态，
   不是陈旧；但说明拿缓存快照与全新连接比对时，必须允许一次重读才算公平。

## 8. 复现命令与产物

在 Windows PowerShell 里（单引号包住 bash 命令）：

```powershell
# 主验证（规格字面：300 s 或 ≥20 新行；Run 1）
wsl -d Ubuntu-24.04 -- bash -lc 'cd /mnt/c/Users/pinky/Desktop/WorkSpace/0-local/ai/codex/wechat && \
  /tmp/dbprobe/venv/bin/python .runtime/live_verify/live_verify.py \
    --seconds 300 --min-new-rows 20 --poll-interval 1.0 --rotate-polls 30 --rotate-interval 1.0 \
    --quiet > .runtime/live_verify/results/run1_specliteral.log 2>&1'

# 强制跑满 5 分钟（Run 2）
wsl -d Ubuntu-24.04 -- bash -lc 'cd /mnt/c/Users/pinky/Desktop/WorkSpace/0-local/ai/codex/wechat && \
  /tmp/dbprobe/venv/bin/python .runtime/live_verify/live_verify.py \
    --seconds 300 --min-new-rows 1000000 --poll-interval 1.0 --rotate-polls 30 --rotate-interval 1.0 \
    --quiet > .runtime/live_verify/results/run2_full5min.log 2>&1'

# fd / data_version 专项（30 s 并列采样 + 20 次 open/close 泄漏检查）
wsl -d Ubuntu-24.04 -- bash -lc 'cd /mnt/c/Users/pinky/Desktop/WorkSpace/0-local/ai/codex/wechat && \
  /tmp/dbprobe/venv/bin/python .runtime/live_verify/connection_probe.py --seconds 30 --cycles 20'

# 2 个 db fd 的归因
wsl -d Ubuntu-24.04 -- bash -lc 'cd /mnt/c/Users/pinky/Desktop/WorkSpace/0-local/ai/codex/wechat && \
  /tmp/dbprobe/venv/bin/python .runtime/live_verify/fd_diagnose.py'

# 文件替换正向对照（合成库，随机 key）
wsl -d Ubuntu-24.04 -- bash -lc 'cd /mnt/c/Users/pinky/Desktop/WorkSpace/0-local/ai/codex/wechat && \
  /tmp/dbprobe/venv/bin/python .runtime/live_verify/replacement_check.py'

# 重新生成报告用的逐轮表 / 轨迹
wsl -d Ubuntu-24.04 -- bash -lc 'cd /mnt/c/Users/pinky/Desktop/WorkSpace/0-local/ai/codex/wechat/.runtime/live_verify && \
  /tmp/dbprobe/venv/bin/python build_report_artifacts.py results/live_verify_<stamp>.json'
```

`live_verify.py` 自带 `PYTHONPATH`（自动把仓库 `src/` 加进 `sys.path`），无需额外环境变量；
密钥路径可用 `--credentials` 覆盖；`--phase cached|rotate|all` 可只跑单阶段；
`--out-dir` 决定 JSON/JSONL 落点。所有脚本均可重复运行，每次输出带时间戳的新文件。

产物清单（写入域 `.runtime/live_verify/` + 本文档）：

| 文件 | 内容 |
|---|---|
| `.runtime/live_verify/live_verify.py` | 主探针（真实类 + 最小 fake 上游 + 三阶段） |
| `.runtime/live_verify/connection_probe.py` | fd 清单 / 泄漏检查 / data_version 并列采样 |
| `.runtime/live_verify/fd_diagnose.py` | 第 2 个 db fd 的归因 |
| `.runtime/live_verify/replacement_check.py` | inode 替换正向对照（合成库） |
| `.runtime/live_verify/build_report_artifacts.py` | 从 JSON 生成逐轮表/轨迹 |
| `.runtime/live_verify/recon_live_db.py` | 库结构/行数/口径侦察 |
| `results/live_verify_20260920_113651.json/.jsonl` | Run 1 汇总 + 逐轮原始记录（含 fd、WAL 大小、每轮状态） |
| `results/live_verify_20260920_113958.json/.jsonl` | Run 2 同上 |
| `results/per_poll_20260920_113651.md`、`..._113958.md` | 全部轮次的逐轮表 |
| `results/trajectory_20260920_113651.md`、`..._113958.md` | data_version 轨迹（压缩 + 完整） |
| `results/connection_probe.json`、`results/fd_diagnose.json`、`results/replacement_check.json` | §6 三组专项原始数据 |
| `results/run1_specliteral.log`、`results/run2_full5min.log` | 两次运行的完整控制台日志 |
| `results/faults_*.log` | faulthandler 输出（本次为空 = 无致命信号） |

> `results/` 里其余更早时间戳的文件（`live_verify_20260920_113507/113635/114657.*`）是
> 代码成形前后的冒烟/复跑样例，数据同样真实，只是时长只有 6–12 s，未用于结论。
