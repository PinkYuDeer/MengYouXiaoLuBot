# 本机 Linux 微信数据库接入：结论、改动与证据

> 工作流汇总（Lead）。分工：Lead + 3 个队友（task-1 取钥回归测试与审计、task-2 真机实时性验证、
> task-3 SIGBUS 机制、task-4 `-shm` 截断触发源）。四个任务均已完成。
> 所有实验只读本机数据、只用 /tmp 合成库；未触碰生产服务器。密钥全程不落盘、不进日志。

## 0. 结论先行

1. **2 秒重连不是刷新成员**：它是"每次轮询前丢掉消息库连接"的产物（旧 `check_new_messages`）；
   成员走 `contact/contact.db`，由插件每 300 s 刷新，另在候选报分消息出现时单独重开
   （`refresh_contact_snapshot()`）。
2. **长连接在真机上保持新鲜**（task-2，436 轮）：缓存读取器 0 次重连、0 个 `-shm` fd 变化、
   0 错误，看到全部新行，结束时与全新连接 **41/41 表**完全一致。**每轮重连对新鲜度零贡献**，
   只把 `-shm` 映射"释放→重建"从 0 拉到每轮 1 次（每轮 ≈2.7 ms vs 缓存 1.4 ms）。
3. **已改代码**：连接缓存 + 文件身份（`st_dev`/`st_ino`）检查；取钥扫描器两处健壮性加固。
   Windows 全量 **467 passed / 8 skipped / 510 subtests**，Linux `test_linux_bot.py` **38 passed**，
   真机取钥仍命中（6.39 s）。
4. **`-shm` 截断是唯一的 SIGBUS 成因，而"每次重开"就是那个截断者**（task-4）：
   SQLite 的 `unixLockSharedMemory()` 在 opener 发现 DMS 锁空闲并取得它时，会把 `-shm`
   **就地截断到 3 字节**；实测"独占附着者"场景 **60 次 open → 60 次 `ftruncate(-shm, 3)`**。
   真机 420 s 只读观测里微信 **有 222/419 采样没持 DMS 锁**，因此旧代码每 2 s 重开一次，
   等于反复制造"截断 `-shm`"的机会；被截断方（含微信自身或我们的缓存读者）在访问 wal-index
   第 1 页时 **SIGBUS**（二分：截断到 0/3 崩，≥136 字节存活，阈值 = `WALINDEX_HDR_SIZE=136`）。
   缓存化消除了我们这一侧的重复 open，**但不让外部截断变得无害**。
5. **`mode=ro` 无法避免写 `-shm`**：SQLite 的 WAL 只读读也必须以 **O_RDWR** 打开 `-wal`/`-shm`；
   真正被 mmap 的只有 `-shm`（32768 B，`rw-s`），`.db`/`-wal` 从不映射。
6. **取钥方法项目自带且可用**：`Config.Cipher` 注册记录 → XOR 解码 → page-1 HMAC；
   用户提供的 19 份凭据 **19/19 开库成功**；项目扫描器在真机 6.3 s 命中。

## 1. Q1：2 秒重连是干什么的

| 事实 | 证据 |
|---|---|
| `database.poll_interval=2.0` 由 `linux_service.py:204-212` 写入机器人配置 | 注释原文：inotify 唤醒是主路径，2 s 只是兜底 |
| 循环每轮先 `check_new_messages()`，无消息时 `_wal_wakeup.wait(poll_interval)` | `linux_bot.py`（`NativeWalMessageService._message_loop`） |
| 旧行为：每轮轮询前 **drop 掉全部消息库连接**，注释理由是"Linux WeChat 与 sqlcipher3 无法可靠刷新长期跨进程快照" | 旧 `check_new_messages` |
| 成员刷新是另一条路：contact 库常驻缓存；插件每 `member_refresh_seconds=300` 重查；候选报分消息出现时才 `refresh_contact_snapshot()` | `plugin.py:437`、`linux_bot.py` `refresh_contact_snapshot` |
| 增量游标 `_table_sequences[(db, table)] = max(local_id)` 在连接之外，重连不重读历史 | `linux_database_service.py:834-846` |

**结论**：2 秒重开针对的是**消息库 WAL 快照**，与成员无关；task-2 已用数据否定"必须重开才新鲜"。

## 2. Q2：不重开、只长连接，能否实时收到新消息

**能。** 两条独立证据：

- 合成 SQLCipher + WAL 跨进程实验（`.runtime/wsl_synth_wal.py`）：长连接逐条看到外部提交
  （1→10 行、`data_version` 递增）；但**持有未结束读事务会钉住旧快照**（外部提交后仍 9，释放后 10）。
- 真机 `message/message_0.db`（task-2，`.runtime/live_verify/`，报告
  `docs/db-access/live-verification.md`）：

| 指标 | Run 1 | Run 2 |
|---|---|---|
| 时长 / 轮数 | 145.41 s / 142 | 301.02 s / 294 |
| 行数 | 94,008 → 94,028（+20） | 94,034 → 94,057（+23） |
| `data_version` | 3 → 30 单调 | 3 → 38 单调 |
| 缓存阶段新建连接 | 0（仅 setup 1） | 0 |
| 连接对象变化 / `-shm` fd 集合变化 | 0 / 0 | 0 / 0 |
| 与全新连接逐表不一致 | 0（终检 41/41 表一致） | 0 |
| sqlite3 错误 / SIGBUS / SIGSEGV | 0 / 0 / 0 | 0 / 0 / 0 |

对照组（模拟旧行为 30 轮×2）：30/30 轮 `-shm` 映射"释放→重建"、30 次 connect，
重连后 `data_version` 恒为新连接基线 3。**结论：重连对新鲜度无贡献，只增加映射重建。**

## 3. 代码改动

### 3.1 连接缓存（Lead，`src/wechat_group_stats/linux_bot.py`）

- 新增模块级 `_file_identity(path)`（`st_dev`, `st_ino`）。
- `_connection()`：缓存命中前比对文件身份；**只有文件被替换才重开**。
- 新增 `_drop_connection()` 覆写（清理身份簿）与 `_rotate_connection()`（计数 + 时间戳）。
- `check_new_messages()`：不再每轮丢弃消息库连接；docstring 记录了 task-2/3/4 的实测依据
  （含"重复 open 是 `-shm` 截断机会、但缓存化不等于免疫"的因果关系）。
- 读连接仍保持：`mode=ro` + `query_only=ON` + autocommit + `cached_statements=0` + 游标必关。

为什么身份检查必要：task-3 的 d1 场景实测——`.db` 被替换后，缓存连接继续返回**已删 inode** 的
400 行，而新连接看到新文件的 7 行。另：替换库时必须连同 `-wal`/`-shm` 一起换，否则 SQLite 会把
旧 WAL 帧重放到新文件（Lead 实测 + 已写入测试注释）。

### 3.2 取钥扫描器健壮性（采纳 task-1 审计的两条差异）

| 差异 | 改动 | 理由 |
|---|---|---|
| 上游按 256 MB 丢弃整段可读区间（`linux_sqlcipher.py:247`）→ 可能**静默漏扫** | `_readable_regions` 上限抬到 **4 GiB** | 注册记录落在超大匿名映射时会表现为"0 命中且无报错"；4 GiB 仍能挡住退化地址空间（实测微信可读内存 ~2.7 GB） |
| payload 长度上限 4096 | 放宽到 **8192** | 与 toolkit 对齐；候选仍过 page-1 HMAC，放宽只多一次读 |
| 其它 3 条（`_skip_mapping` 名单、短读、全 `0xff` 拒绝） | **不改** | 分别是性能/低概率/更严格 |

改后实测：真机取钥 6.39 s（改前 6.32 s）、23 候选、命中且与凭据一致。

### 3.3 测试

- 新增 `tests/test_wechat_db_keys.py`（task-1）：16 个用例 + 400 条 fuzz；含 page-1 HMAC KAT、
  掩码/切窗/过滤变体、注入式内存镜像 pipeline（非空性用"指针挪 1 字节 → 0 候选"证明）、无进程负例。
- 更新 `tests/test_linux_bot.py::NativeSnapshotTests::test_message_connections_stay_cached_across_polls_and_preserve_cursor`：
  缓存复用 + 游标保留 + 计数、POSIX 真实 inode 替换（Windows 用身份模拟，因为 Windows 不允许替换
  仍被打开的文件）、"替换必须连 sidecar 一起换"的注释；`NativeScannerTests` 增加 4 GiB 上限断言。

## 4. SIGBUS 机制与触发源（task-3 + task-4）

**能杀进程的只有一件事：`-shm` 被就地截断到 ≤3 字节。**

- task-3（17 场景矩阵，跑 3 遍一致）：`-shm` 同 inode 截断到 0 → SIGBUS（空闲截断、重连读者、
  **缓存读者也会崩**）；faulthandler 栈落在 `sqlcipher3._sqlite3`。
  **不崩**：`-shm` unlink+重建（120 次）、`-wal` 截 0/unlink+重建、`.db` 截 0、`.db` 换 inode、
  checkpoint 空闲/持读事务、截断到 16 KiB（含 1502 帧大 WAL）。
- task-4（触发源）：
  - **churn 假说被否定**：有写者附着时，592 次重连 **0 次** `ftruncate(-shm)`，DMS 锁 80/80 被持有。
  - **机制真实**：当 churner 是唯一附着者时 **60 次 open → 60 次 `ftruncate(-shm, 3)`**，
    一次 open 一次截断（对应 `unixLockSharedMemory()` 的 F_GETLK → truncate-to-3）。
  - **真机 420 s 只读观测**（18 个 sidecar，stat + inotify + `/proc/locks`，不开库）：
    `-shm` **0 次 size/inode 变化**；微信持 DMS 锁 197/419 采样后释放，**释放过程无文件变化**；
    WAL 写入 1273 次。→ 微信自己不会重置 `-shm`。
  - 二分：截断到 **0/3 → 崩**，**≥136 → 存活**，阈值正好 `WALINDEX_HDR_SIZE = 48*2+40 = 136`。
  - 推论（未复现）：真机上的截断者最可能是"在库空闲时打开库的进程"（旧代码每 2 s 就是一次），
    或非 SQLite 参与者的就地重写（备份/还原/copy-over）、fork 继承映射但未持 DMS 锁。
- **缓解排序（修订）**：① **检测 + 进程监督**（SIGBUS 在进程内不可捕，触发者仍未完全定位；
  systemd `Restart=on-failure/always` 已覆盖部分）② **copy-then-read**（唯一免疫，牺牲实时性）
  ③ **缓存长连接 + 身份检查**（已有；降低暴露、不免疫）④ 新增廉价建议：每轮 `stat(-shm)`，
  size 非 32768 倍数或 inode 变化就 drop+reopen（有 TOCTOU 残留）⑤ 不持读事务/游标（已有）
  ⑥ 读者不 checkpoint（已有）⑦ 降轮询频率（收益有限）。

## 5. 取钥与凭据（task-1 + Lead）

- 项目实现与用户 toolkit **算法等价**：类名、32 字节 XOR mask、正则、候选切窗、过滤、指针链
  （`+0x18` → `config+0x90` → `{ptr@+8, len@+16}`）、page-1 HMAC 判据逐项一致；
  3000 例差分 fuzz **0 不一致**。
- 真机：`.runtime/wsl_project_keyscan.py`（服务用户 + `cap_sys_ptrace` 解释器）
  → 6.32 s、`scanned_pids=1`、`candidates=23`、命中且与凭据一致。
- **运行要求**：`linux_bot.py` 的 `_wechat_pids()` 要求被扫描进程 `st_uid == os.getuid()`，
  因此**不能用 root 跑**（root 时 uid 不匹配 → 0 个 pid）；要用服务同用户 +
  带 `cap_sys_ptrace=ep` 的解释器（本机：`/home/pinky/.local/share/wechat-rt-hook/wxrt-python`）。
- 凭据核对：`db-credentials.txt` 19 个库 → page-1 HMAC **19/19 命中**、sqlcipher3 开库
  **19/19 成功**（4.12.0）。
- 已知陷阱：明文 `x'<hex>'` 扫描在 4.1.13.9 上**基本失效**（toolkit 实测 1393 处字面量 0 命中；
  Lead 广扫 11.3 GB / 36,474 个 32 字节候选 0 命中）——必须走 `Config.Cipher` 路径。

## 6. 产物索引

| 文件 | 内容 |
|---|---|
| `docs/db-access/00-context.md` | 共享上下文（含更正记录）、环境、硬约束 |
| `docs/db-access/live-verification.md` | task-2 真机验证报告（逐轮表、轨迹、命令、边界） |
| `docs/db-access/sigbus-mechanism.md` | task-3 17 场景矩阵、机制、缓解排序 |
| `docs/db-access/shm-truncation-trigger.md` | task-4 触发源：churn 否定、DMS/截断机制、真机 420 s 观测 |
| `docs/db-access/key-scan-audit.md` | task-1 取钥等价性证据 + 5 处差异与补丁 |
| `.runtime/wsl_dbprobe.py`、`wsl_synth_wal.py`、`wsl_shm_flags.py`、`wsl_project_keyscan.py`、`wsl_verify_creds.py` | Lead 的只读探针 |
| `.runtime/sigbus/`、`.runtime/live_verify/`、`.runtime/shm_trigger/` | 队友实验与原始证据（可重跑） |

## 7. 未决与建议下一步

1. **触发源仍未完全锁定**：真机观测窗口内没抓到 `-shm` 被截断；候选是"空闲期首次打开的进程"
   （已由本次改动消除我们自己这一侧）或非 SQLite 参与者的就地重写。若要继续：对 `-shm` 做
   fanotify 级观测（需要权限），或在下次复现时抓 `/proc/locks` 与打开者。
2. **可选加固**：① 每轮 `stat(-shm)` 探测截断后重开（廉价，有 TOCTOU）；② 把 `-wal`/`-shm`
   纳入身份检测；③ 读路径"复制后读"方案（免疫但牺牲实时性），可作为可配置选项。
3. **进程监督**：确认 systemd 单元对 SIGBUS（信号 7）的重启与告警行为。
4. **生产同步**：本机结论不能直接假设服务器一致；按 `AGENTS.md` 先提交、再比较文件、只重启受影响服务。
5. **既有 flaky 测试**（与本工作无关）：`tests/test_online_points.py::SeasonConfigTest::
   test_cloud_baseline_cache_requires_current_remote_and_local_file` 依赖
   `st_mtime_ns/st_ctime_ns/st_ino` 的同尺寸重写签名，Windows 上约 2/3 概率失败；建议单独修。
