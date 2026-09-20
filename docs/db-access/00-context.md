# 本机微信数据库接入：共享上下文（Team 工作底稿）

> 维护者：Lead。所有队友开工前先读本文件；结论都带证据，勿凭印象改写。
> 时间基线：2026-09-20 11:2x–11:3x（Asia/Shanghai）。

## 1. 目标

让**本机（WSL2）Linux 微信 4.1.13.9** 的 SQLCipher 库可被项目安全、实时地读取，
并解决"每轮关闭重连参与 WAL/SHM 初始化 → SIGBUS"的问题。生产端 `/opt/wechat-points`
不在本次范围内，禁止任何服务器操作。

## 2. 已确认结论（Lead 实测）

**Q1：2 秒重连是干什么的？——不是刷新成员。**

- `linux_service.py:204-212` 把 `database.poll_interval=2.0` 写进机器人配置；实际循环在
  `linux_bot.py:2065-2113`（`NativeWalMessageService._message_loop`）：每轮先
  `db.check_new_messages()`，无消息时 `_wal_wakeup.wait(poll_interval)` 等 inotify，
  2 秒只是兜底上限。
- `linux_bot.py:1925-1944` 的 `NativeCurrentAccountDatabaseService.check_new_messages`
  在**每次轮询前 drop 掉所有消息库连接**（注释理由："Linux WeChat 和 sqlcipher3 不能可靠
  刷新长期跨进程快照"）。
- 成员走的是另一条路：`contact/contact.db` 常驻缓存，由插件每
  `member_refresh_seconds=300` 秒重新查询（`plugin.py:437`）；只有遇到候选报分消息时才
  通过 `refresh_contact_snapshot()`（`linux_bot.py:1996-2014`）单独丢弃 contact 连接。
- 增量游标 `_table_sequences[(db, table)] = max(local_id)` 在连接之外
  （`linux_database_service.py:834-846`），重连不会重读历史。

**Q2：不关闭重连，长连接能否正确实时收到新消息？——能。**

- 真实库（`message_0.db` 62.9 MB，46 张表）单条长连接 90 秒：
  基线 94,546 行 → 94,562 行，`PRAGMA data_version` 4→24（20 次外部提交），
  **每次变化都看到**；结束时新开连接结果一致（94,562）。探针：`.runtime/wsl_dbprobe.py`。
- 合成 SQLCipher+WAL 跨进程实验（`.runtime/wsl_synth_wal.py`）同样逐条可见；
  但**持有未结束读事务会钉住旧快照**（9 → 外部提交后仍 9 → 释放后 10）。
- `mode=ro` 的真实打开标志：`message_0.db` = O_RDONLY，**`-wal`/`-shm` = O_RDWR**
  （fdinfo flags `02500002`）——SQLite 规定 WAL 只读读也必须写 shm，无法避免；
  证据：`.runtime/wsl_shm_flags.py`。
- 重连成本：新建连接+PRAGMA key+首次查询 ≈ **0.9–1.05 ms**，缓存连接查询 ≈ **0.004 ms**。
- **新增实测（Lead，12:0x，Linux 上跑 `tests/test_linux_bot.py`）**：把库文件原地替换（`os.replace`）
  但**不删除旧的 `-wal`/`-shm`** 时，SQLite 会把旧 WAL 的帧**重放到新文件**上
  （新旧连接都读到 `[(1,), (2,)]`）。结论：文件身份变化检测（st_dev/st_ino）是必要的，
  而"替换库"必须连同 sidecar 一起替换；诊断脚本 `.runtime/repro_replace_linux.py`。
  该现象已写进 `NativeSnapshotTests` 的 POSIX 分支注释（测试里显式删除 sidecar 后再断言）。

## 3. 已实施改动（Lead，等队友产物后继续集成）

### 3.1 连接缓存（解决 2 秒重连）

> **最终方案是只读 mount namespace 下的源库缓存连接。** 私有 WAL 镜像曾作为中间方案，
> 后经严格只读 bind-mount 实验证实没有必要。最终实现与证据见
> `docs/db-access/README.md`；SQLCipher 直接读取源库及微信维护的 WAL/SHM，但内核层禁止
> bot 对整个数据树执行任何写入。

`src/wechat_group_stats/linux_bot.py`：

- 新增模块级 `_file_identity(path)`（`st_dev`, `st_ino`）。
- `_connection()`：缓存命中前比对文件身份；只有文件被替换才重开。
- 新增 `_drop_connection()` 覆写（清理身份簿）与 `_rotate_connection()`（计数+时间戳）。
- `check_new_messages()`：不再每轮 drop 全部消息库连接，只轮询缓存连接。
- 测试 `tests/test_linux_bot.py::NativeSnapshotTests::
  test_message_connections_stay_cached_across_polls_and_preserve_cursor`
  （POSIX 走真实 inode 替换，Windows 用身份模拟）。
- 全量测试：**451 passed, 8 skipped, 110 subtests passed**（`python -m pytest tests -q`）。
  注意：单独跑 `tests/test_linux_bot.py` 会有 2 个 `wechat_ai_bot` 导入失败，
  是既有的 PYTHONPATH/测试顺序问题，与本次改动无关。

## 4. 取钥方法（用户提供的 toolkit）

> **更正（Lead，11:4x）**：项目**已经内置** Config.Cipher 方法，不需要移植。
> `linux_bot.py:22`（`_CONFIG_CIPHER_NAME`）、`:23`（XOR mask）、`:77-115`
> （`decode_config_cipher_keys`）、`:1682-1867`（`NativeSqlCipherKeyScanner`，含
> `+0x18 → config+0x90 → {ptr@+8,len@+16}` 指针链）、`:2186` 接线。上一版说
> "项目内取钥在 4.1.13.9 上不可用"是**错的**：那时跑的是上游
> `lib/wechat-ai/.../linux_sqlcipher.py` 的纯明文扫描器（只扫 `x'<hex>'`），
> 而项目包装层已经走注册记录+XOR 的路。
>
> **实测（Lead，11:47）**：用项目自己的扫描器对真实
> `message/message_0.db` 取钥 —— `elapsed 6.32s`、`scanned_pids=1`、
> `candidate_count=23`、`found_key_count=1`、**与用户提供的凭据一致**。
> 命令：`/home/pinky/.local/share/wechat-rt-hook/wxrt-python .runtime/wsl_project_keyscan.py`
>
> **运行要求（易踩）**：`linux_bot.py:1855` 要求被扫描进程 `st_uid == os.getuid()`
> （避免误扫别的进程）。因此**不能用 root 跑**（root 时 uid 0 ≠ 微信 uid 1000，返回 0 个 pid），
> 要用服务同用户 + 带 `cap_sys_ptrace=ep` 的解释器
> `/home/pinky/.local/share/wechat-rt-hook/wxrt-python`（已存在）。

Toolkit 作为方法参考仍然有用（`.runtime/wechat-db-toolkit/wechat-db-toolkit/`，只读）：

- 4.1.13.9 内存里**不再保存明文 raw key**：直接扫 `x'<hex>'` 实测 1393 处字面量、0 命中
  （Lead 自己的广扫也复现：11.3 GB、99,006 个 hex 段、36,474 个唯一候选、0 命中，
  `.runtime/wsl_dbprobe.py --poll-seconds 0`）。
- 正确路径：搜 `com.Tencent.WCDB.Config.Cipher` → 取注册记录（`{name,…,payload_ptr,payload_len}`）
  → 固定 32 字节 MASK 循环 XOR 解码 → 抽 `x'<64..192 hex>'` → **page-1 HMAC 校验**
  （`mac_key = PBKDF2-SHA512(raw_key, salt^0x3A, 2, 32)`，比对 page1 末尾 16 字节）。
- 每库一把 key（19 个库 19 把，salt 不同 → key 不同）。
- 主工具：`keyscan/config_cipher_keyscan.py`（stdlib，约 5 秒；结果路径硬编码为
  `/home/pinky/wx/dbkeys.txt`）；判据自证：`oracle/validate_oracle.py`。
- 凭据：`credentials/db-credentials.txt`，格式 `<相对库路径>\t<64hex raw key>`；
  附件副本在
  `C:\Users\pinky\.dsh\attachments\v1\files\8f\8fd1a6eea76c77197c932657044c3957785cc764bad52428e53e5e4354ec3604\db-credentials.txt`。

## 5. 执行环境（WSL）

- 微信：WSL2 `Ubuntu-24.04`，`/opt/wechat/wechat` 4.1.13.9，进程 `wechat`（pid 会变），
  数据根 `/home/pinky/xwechat_files/wxid_wiy0fwbyngne22_4781/db_storage`。
- SQLCipher 驱动：`/tmp/dbprobe/venv/bin/python`（已装 `sqlcipher3-binary`，只读探针用）。
- 读内存取钥需要 `CAP_SYS_PTRACE`：`wsl -d Ubuntu-24.04 -- sudo ...` 或 sudo 直接跑。
- Windows 侧仓库路径在 WSL 里是 `/mnt/c/Users/pinky/Desktop/WorkSpace/0-local/ai/codex/wechat`。
- Windows→WSL 调用模板（PowerShell 单引号包住 bash 命令，避免引号被吃）：
  `wsl -d Ubuntu-24.04 -- bash -lc '<命令>'`
  或直接 `wsl -d Ubuntu-24.04 -- /tmp/dbprobe/venv/bin/python /mnt/c/.../脚本.py`

## 6. 硬约束

1. **禁止修改 `lib/wechat-ai`**（上游只读参考）。
2. **生产只允许在 bot 的只读 mount namespace 内打开线上库**；应用必须校验最长匹配挂载为
   `ro` 后才能开库。诊断脚本若不在该 namespace 内，仍须复制到 `/tmp` 后再打开。
3. **密钥只在本机进程内使用**：不得打印、不得写入仓库、不得出现在回复/日志/文档里。
   报告只写"命中/未命中、数量、耗时"。
4. 不碰生产服务器（无 ssh、无 server_ops.py），不重启本机微信。
5. 产物写在自己任务声明的写入域内，不要改别人的文件。

## 7. 产物与写入域

| 任务 | 写入域 |
|---|---|
| keyscan-port | `src/wechat_group_stats/wechat_db_keys.py`、`tests/test_wechat_db_keys.py` |
| live-verify | `.runtime/live_verify/`、`docs/db-access/live-verification.md` |
| sigbus-analyst | `.runtime/sigbus/`、`docs/db-access/sigbus-mechanism.md` |
| Lead | `src/wechat_group_stats/linux_bot.py`、`docs/db-access/00-context.md`、`docs/db-access/README.md`、`.runtime/wsl_*.py` |

## 8. 未决问题

- 取钥路径已确认可用（见 §4 更正）：项目自带 Config.Cipher 扫描，实测 6.32 s 命中且与凭据一致。
  task-1 已改派为"给现有扫描器补回归测试 + 审计与 toolkit 的 5 处宽松度差异（附可直接套用的 diff）"，
  **不再新建第二个扫描器模块**。
- 生产服务器上同一版本是否也在静默失败？**未验证**（本机副本无服务器访问权）。
  注：服务器 bot 以服务用户运行且有 `CAP_SYS_PTRACE`，与本次本机成功条件一致，风险低于先前判断。
- SIGBUS 的触发条件与最小复现（任务 sigbus-analyst）。
