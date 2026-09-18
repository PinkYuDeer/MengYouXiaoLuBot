# 04 · 运维 / 脚本 / 配置边界 / 测试与仓库状态地图

> 观察基线：2026-09-12 01:26–01:32 +08:00，分支 `linux`，Windows 测试/同步副本。
> 只读映射：本文件之外未改动任何文件，**未重跑测试**（Lead 已测），未执行 SSH / `.runtime/server_ops.py` / Docker / 生产操作。
> 并发写入提示：另一会话正在改写 `src/wechat_group_stats/linux_bot.py`（01:24:11）、`tests/test_linux_bot.py`（01:24:23）、`config/群组简称表.csv`（01:25:58）并驱动 `.runtime/` 探针；本文件中的 mtime / 计数均为上述时刻的快照。
> 生产 `/opt/wechat-points` 与本副本是否一致 **未确认**（接手说明 L13：服务器目录无 `.git`，本次未做任何比对）。

## 0. 速览（8 条）

1. HEAD 只有 **3 个提交**（2026-08-31），却跟踪 41 个文件；工作树 **96 条脏状态**、**无 git 远端**——大量关键代码未入库（§1）。
2. 生产 = `/opt/wechat-points`；本机一律 `-LocalOnly`，上传需显式 `-AllowLocalUpload`（§2）。
3. `scripts/` 是 Windows/Docker 与交付打包，`scripts/linux/` 是服务器原生 systemd 路径，两者不通用（§3）。
4. 交付 ZIP 白名单 45+1 个文件；**当前因 `README-交付版.md` 缺失必然构建失败**（§4）。
5. `.runtime/server_ops.py` = 密码 SSH + SFTP + 远端命令；凭据只从桌面 `server.txt` 读进内存，绝不回显、绝不入库（§5）。
6. `config/` 一半未跟踪，`data/`(1592 MiB) 全未跟踪；`data/linux/` 在本副本**不存在**（§6）。
7. 测试：`PYTHONPATH=plugins/group-stats-plugin/src uv run --with pytest pytest tests -q`；当前 **388 个测试方法 = 377 passed + 11 skipped**（§7）。
8. `nodeids` 缓存是跨运行并集（425），**不能当用例总数**；376→377 的 +1 只能定位到文件、无法定位到具体方法（§7 第 4 条）。

## 1. 仓库与版本控制状态

- 分支 `linux`，无 upstream（`git status -sb` 首行 `## linux`）；`.git/config` 中**没有 `[remote]`**，仅有子模块 URL → 印证 `AGENTS.md` L12「没有默认 Git 远端同步路径」。
- 提交只有 3 个，全部由 `PinkYuDeer` 于 2026-08-31 提交：

| 提交 | 时间 (+08:00) | 标题 |
|---|---|---|
| `807582e`（HEAD） | 2026-08-31 16:47:12 | Fix PowerShell export encoding and diagnostics |
| `f6fba18` | 2026-08-31 16:44:02 | Implement room aliases and improve car matching |
| `68de837` | 2026-08-31 14:32:59 | Baseline: WeChat group stats collector, points analysis, and Excel export |

- HEAD 仅跟踪 **41 个文件**（`git ls-files`），其中包含被文档称为“陈旧构建产物”的 `plugins/group-stats-plugin/build/lib/**` 与 `src/wechat_group_stats_plugin.egg-info/*`；`AGENTS.md`、`README-Linux.md`、`docs/`、`hooks/`、`kdocs/`、`scripts/linux/`、`01..05-*.cmd`、`.gitattributes` **都不在版本控制内**（`CLAUDE.md` 反而是跟踪的）。
- 工作树大范围脏：快照 01:30:00 共 **96** 条状态 = 74 `??` + 21 ` M` + 1 ` D`；`git diff --stat HEAD` = 22 个跟踪文件、+4973/-361。分类（不逐文件罗列）：
  - `tests/`：25 个新文件未跟踪，另 3 个跟踪文件被改（`git diff --stat HEAD -- tests/` = +1716 行）；pytest 无历史基线。
  - `src/wechat_group_stats/`：19 个未跟踪模块（`linux_*.py`、`realtime.py`、`online_points.py`、`native_receiver.py`、`activity_stats.py` 等）+ `points.py`/`rooms.py`/`stats_cli.py` 被改。
  - `scripts/`：9 个未跟踪（含整个 `scripts/linux/`）+ `export_points_excel.ps1`/`build_points_workbook.mjs` 被改。
  - `plugins/`：4 个跟踪文件被改（`plugin.py` +886 行、`store.py` +566 行）+ 2 个未跟踪（`backfill.py`、`member_query.py`）。
  - `config/`：4 个未跟踪（`linux_service.toml`、`在线积分表.json`、`奖惩表.csv`、`赛季时间表.csv`）+ 2 个被改（`积分别名表.csv`、`群组简称表.csv`）+ 1 个删除（`points_aliases.toml`，改放 `data/points_aliases.toml`）。
- 游离根文件：`=`（0 字节，`2026-09-11 10:13:40`）；`cursor.md/` 目录下**只有一个嵌套 `.git/`**（HEAD/config/hooks/objects/refs，无工作树文件）；两者均未跟踪。
- 子模块：`lib/wechat-ai` = `7b013ecfc445cdbe42541aa0cfdb4679103ea96f (heads/master)`，工作树干净（`git submodule status` 无 `+`/`-`）。`lib/wechat-rt-hook/` 不是子模块，是未跟踪的参考副本（`VERSION`/`MANIFEST.sha256`/`check.sh`/`start_receiver.sh`）。
- 体量（只读统计，供磁盘/交付评估）：`.git` 9.5 MiB、`.venv` 60.6 MiB、`lib` 12.2 MiB、`outputs` 85.5 MiB、`data` 1592 MiB、`.runtime` 1014 MiB。

## 2. Windows 测试副本 vs 生产 Linux 端

- 生产唯一位置 = **`/opt/wechat-points`**（`README-Linux.md` L3/L7；`AGENTS.md` L7；接手说明 L9/L15）。本机是开发/测试/偶尔同步核对副本，**默认只跑 `-LocalOnly`**：`0-本机测试同步端说明.md` L3-7（L7 明确“需要有意同步测试时才用 `-AllowLocalUpload`”）。
- 硬闸门：`scripts/publish_points_online.ps1` L16-18 直接 `throw`，除非传 `-LocalOnly` 或 `-AllowLocalUpload`；`05-publish-online.cmd` L4 固化 `-Trust -LocalOnly`（“No online document was uploaded.”）。
- 本机允许：跑测试（§7）、`uv run` 分析/导出、`-LocalOnly` 生成发布源、Windows Docker 采集路径（`compose.yaml`，仅绑 `127.0.0.1`，L38-40）。本机禁止：生产修复/服务重启/客户微信登录/在线上传（接手说明 L15、`README-Linux.md` L3）。
- 仅 Linux 可用：`scripts/linux/*.sh`（systemd/原生运行时，`README-Linux.md` L5「不需要 Docker」）、`scripts/linux/verify_native_receiver.py`（读 `.runtime/native-events.jsonl` + 采集库，docstring L4-7）、`src/wechat_group_stats/linux_*.py`、`hooks/receiver/**`（Linux 微信 Hook）。`.gitattributes` 强制 `*.sh/*.service/*.timer` 为 LF，跨端拷贝时必须保留。
- 两套操作面**不可互换**（同一个业务动作在两端的入口）：

| Windows 交付端 | Linux 生产端 | 说明 |
|---|---|---|
| `01-setup.cmd` → `scripts/setup_delivery.ps1` | `bash scripts/linux/setup.sh` | 前者装 Docker，后者装 systemd/原生运行时 |
| `02-start-login.cmd` / `04-stop.cmd`（`docker compose up -d`/`stop`） | `bash scripts/linux/run.sh start|stop`（systemd 单元） | 生产服务名见接手说明 L99-101 |
| `03-export-all.cmd` / `scripts/export_points_excel.ps1` | `bash scripts/linux/export_points_excel.sh` | 都是 `wechat-stats points` → 工作簿 |
| `05-publish-online.cmd`（固化为 `-Trust -LocalOnly`） | `bash scripts/linux/publish_points_online.sh -Trust [-LocalOnly]` | 生产不加 `-LocalOnly` 才真正上传 |
| — | `bash scripts/linux/run.sh login` / `kdocs-login` | 微信与金山登录只在服务器（接手说明 L176） |

## 3. 脚本清单（`scripts/` 与 `scripts/linux/`）

| 脚本 | 作用与关键参数 |
|---|---|
| `export_points_excel.ps1` | 本机积分表导出。`param` L1-11：`-Room`(空=全群+跨群汇总)、`-Date`、`-Start`/`-End`(必须成对, L19-21)、`-Output`(仅单群, L25-27)、`-OutputDirectory`(默认 `outputs\points`)、`-Trust`、`-WatchSeconds`。流程：`uv run wechat-stats points <room> --json-output … --progress`（L117-121，可选 `--trust`）→ `uv run wechat-points-workbook …`（L154）。**已不走 Node**。 |
| `publish_points_online.ps1` | 发布源 + 上传。`param` L1-11：`-Date -Room[] -Trust -LocalOnly -AllowLocalUpload -Force -Url -Output`。远端配置从 `config/*.json` 里取带 `url`+`output` 的（L27-40）；`-LocalOnly` 时不上传但仍生成异常包（`README-Linux.md` L142）；上传用 `kdocs-cli.exe`（L292-312）→ `uv run wechat-points-publish --with-captain-summary [--local-only]`（L315-324），队长表 L358-360。 |
| `export_activity_stats.ps1` | 活跃度表：`-Date -Room[] -Trust -Output`（L2-7）→ `uv run wechat-activity-export`（L13-18）。 |
| `export_member_changes.ps1` | 群成员变动：`-Room[] -Start -End -Output`（默认 `outputs\online\微信群成员变动.xlsx`，L6）→ `uv run wechat-member-changes`（L13-17）。 |
| `start_collector.ps1` | 校验 `.env` 存在（L5-7）→ `docker compose up -d` + `compose ps`（L14/L23）→ 打开 `https://localhost:3101`（L29）。 |
| `stop_collector.ps1` | `docker compose stop`（L6），保留本地登录与数据（L14）。 |
| `build_delivery.py` | 交付 ZIP 构建，见 §4。 |
| `setup_delivery.ps1` | 交付端首次安装，见 §4。 |
| `finalize_historical_baseline.py` | 一次性固化赛季历史基线：位置参数 `confirmations_xlsx`，`--season`(默认 S3)、`--database/--rooms/--aliases/--seasons/--legacy-workbook/--history-confirmations/--output`（L82-92）。 |
| `build_points_workbook.mjs` | 旧 Node 工作簿生成器（`@oai/artifact-tool`，argv = `analysis.json output.xlsx preview-dir`，L3-8）。**当前无任何脚本调用**（全仓检索仅 `AGENTS.md`/`CLAUDE.md` 提及）→ 已被 `workbook_cli.py` 取代（`pyproject.toml` L21-22 注释：“avoids a private, host-specific Node runtime”）；`AGENTS.md` 对它的描述已过期。 |
| `scripts/linux/run.sh` | Linux 唯一入口：设置 `PYTHONPATH=…/src`、`PYTHONUTF8=1`、`PATH=.runtime/linux/bin`（L6-8），要求 `.venv/bin/python`（L9-12），按首参分发 `publish|export → linux_pipeline`、其余 → `linux_service`（L13-19）。 |
| `scripts/linux/{publish_points_online,export_points_excel,install_services,start_collector,stop_collector,kdocs_login}.sh` | 全部 3 行包装，分别转发 `run.sh` 的 `publish/export/install-services/start/stop/kdocs-login`。`-Trust/-LocalOnly/-Date/-Room` 由 Python 侧解析（语义见接手说明 L179：`-Trust` 收中高可信，`-LocalOnly` 不上传不通知异常）。 |
| `scripts/linux/setup.sh` | CentOS 8/Ubuntu 24.04 原生安装：禁 root（L7-10）、禁路径含空格/冒号/百分号（L11-14）、仅 x86_64（L15-18）、包列表 L21-45、装 uv（L50-53）、初始化子模块（L59-65）、装微信 deb/rpm（L67-81）、`uv python install 3.12` + `uv sync --locked`（L87-91）、建 `.venv-bot` 并装 CPU torch（L93-98）、kdocs + systemd（L100-101）。 |
| `scripts/linux/verify_native_receiver.py` | Hook 事件 vs 采集库对账：`--events --database --start --end [--json]`（L44-48）；采集库只读打开（docstring L9-13）。 |
| `scripts/linux/centos-fonts-compat.spec` | 为 CentOS 8 生成字体依赖别名 RPM，供 `setup.sh` L74-75 使用。 |

- 旁证：`scripts/__pycache__/` 里残留 4 个**已删除**临时脚本的字节码（`_deploy_send_optimization`、`_tmp_member_refresh_deploy`、`_tmp_remote_member_refresh_deploy`、`_tmp_server_recalculate`，含 `cpython-312/313`）——一次性部署脚本未入库，只剩 `.pyc`。

## 4. 交付/打包路径

- `scripts/build_delivery.py` 用**显式白名单**（`FILES`，L18-65，共 45 项）构建“无凭据 Windows 交付 ZIP”；L72 追加 `README-交付版.md → README.md`（因 `pyproject.toml` 需要 README）。排除：`data/`（除 L35-37 显式三个数据文件）、`outputs/`、`.runtime/`、`tests/`、`scripts/linux/`、`hooks/`、`kdocs/`（除 `SKILL.md` + `scripts/setup.ps1`）、`.env*`、`lib/`。
- 产物默认落 `outputs/delivery/炉石萌友小酒馆积分工具-交付版-{YYYYmmdd-HHMMSS}.zip`（L123-126），内部根目录 `wechat-points/`，附 `MANIFEST.json`（含各文件 sha256，L88-97）；用 `open("xb")` 独占创建（L100）保留历史压缩包，并做 CRC/名单/逐文件内容三重校验（L105-113）；输入逃逸与符号链接防护在 L77-83。
- **当前不可用（已确认）**：`README-交付版.md` 不存在（`Test-Path`=False），L72+L76 的 `resolve(strict=True)` 会立刻抛错；其余 45 项白名单文件全部存在（AST 解析后逐个 `is_file()` 校验）。成功时归档条目固定 **47** 个 = 45（白名单）+ 1（`README-交付版.md`→`README.md`）+ 1（`MANIFEST.json`），脚本输出 `Verified 47 files: …`（L127-130）。
- `scripts/setup_delivery.ps1`（交付端首装，5 步）：Docker 存在且运行（L41-57）→ 缺 uv 时用 winget 安装（L59-75）→ 由 `.env.example` 生成 `.env`（随机替换密码/token，不回显，L77-89）→ `uv sync --locked`（L92-94）→ kdocs 客户端（L95-98）→ `docker compose build`（L99-102），末尾提示跑 `02-start-login.cmd`（L109）。
- 现存归档：`outputs/delivery/` 仅 2 个文件——`炉石萌友小酒馆积分工具-v0.1.zip`（2026-09-02，1,117,777 B，非白名单产物的旧命名）与 `wechat-ai-sqlcipher-keyscan-20260911.zip`（4,741 B 探针包）。

## 5. `.runtime/server_ops.py`：能力与凭据红线

- 能力：paramiko 密码登录（L42-44，`allow_agent=False, look_for_keys=False`，超时 20s）；`--put LOCAL REMOTE` / `--get REMOTE LOCAL` SFTP 传输（L48-55）；位置参数为远端命令，`exec_command` 90s 超时并透传 stdout/stderr、以远端退出码结束（L56-64）。首次连接把主机密钥固定到 `.runtime/production_known_hosts`（L26-34、L38-40；该文件当前 96 B）。
- 凭据定位：`Path.home() / "Desktop/server.txt"`（L20），正则提取 `user|pass|server|port`（L21），格式不符即退出且**不打印任何值**（L24-25）；SSH 异常也只报类型（L45-46）。
- 红线（接手说明 L11）：桌面 `server.txt` 只读使用，**不得复制进项目、日志、命令输出或回复**。本次仅核对存在性与大小（存在，57 B），未读取内容。仓库内没有第二个引用 `server_ops.py` 的文件；`.runtime/` 被 `.gitignore` L17 整体忽略。
- `.runtime/` 现状（只列名字/大小，不读内容）：327 个散落文件 + 18 个子目录，约 1014 MiB；含微信安装包与反汇编探针（`wechat-4.1.13.9*`、`WeChatLinux-4.1.0.16-x86_64.deb`）、`node_modules`(335 MB)、`vendor`(112 MB)、`uv-deploy-cache`(33 MB)、生产 `server-*.py`/`server-*.toml` 快照、登录与 RPA 截图。mtime 直到 01:27 仍在变化（并发会话），**不可当作稳定历史**。

## 6. `config/` 与 `data/` 边界

| 路径 | 作用 | 版本控制状态 |
|---|---|---|
| `config/积分别名表.csv` | `模板中ID,群昵称ID,战网ID`，工具会回写 | tracked + 已修改 |
| `config/群组简称表.csv` | 群名/简称/稳定房间 ID，计分白名单 | tracked + 已修改（01:25:58） |
| `config/赛季时间表.csv` | 赛季区间 | **未跟踪** |
| `config/奖惩表.csv` | 按战网 ID+赛季调局数 | **未跟踪** |
| `config/在线积分表.json` | 在线表 URL、文案池、定时公告 | **未跟踪** |
| `config/linux_service.toml` | 实时服务/通知/定时任务 | **未跟踪**（生产同文件在 `.runtime/server-current-linux_service.toml`） |
| `config/points_aliases.toml` | 旧格式残留，工作树已删除 | tracked 但 ` D`；等价物移到 `data/points_aliases.toml`(148 B) |

- `data/` 整个目录**未被 git 跟踪**（`git ls-files data/` 为空；`.gitignore` L10），本机实测 1592 MiB：`data/wechat-ai/`（6726 文件/1.67 GB，含账户库、采集库、运行图片）+ 7 个散文件（`报分消息确认表.csv`、`队长确认表.csv`、`历史积分ID确认表.csv`、`赛季历史积分基线.csv`、`炉石萌友小酒馆【内战积分表】.xlsx` 等）。分析端必须**只读**打开采集 SQLite/WAL（接手说明 L91）。
- 接手说明 L57 提到的 `data/linux/`（实时发布状态、通知记录、水位）**在本副本不存在**（`Test-Path`=False）→ 文档漂移，或该目录只在生产端存在（未确认）。
- 其他忽略项：`.env`(L1，实测 443 B)、`exports/`(L13)、`outputs/`(L14)、`.runtime/`(L17)。`outputs/` 布局：`delivery/`(2)、`online/`(17 文件/68 MiB，发布源与队长表)、`points/`(空)、`activity*/`、`member-departures-20260905/`、两个 `01a0…` 临时目录(16.7 MiB)。
- 规则：不要用本机 `data/`、`.runtime/`、`.env` 覆盖服务器对应目录（接手说明 L61）。注意交付白名单**故意包含 3 个 `data/` 文件**（`build_delivery.py` L35-37），所以“`data/` 不打包”只对其余部分成立。

## 7. 测试套件与 +1 漂移

- 运行方式（接手说明 L137-142；`AGENTS.md` L137-141 / `CLAUDE.md` L126-130）：`$env:PYTHONPATH='plugins/group-stats-plugin/src'; uv run --with pytest pytest tests -q`；插件包不在根 venv，必须给 PYTHONPATH。`pytest` 不是声明依赖（`pyproject.toml` L11-23 无 pytest；`AGENTS.md` L145），首次执行由 uv 临时解析。
- 实测口径：Lead 报 **377 passed / 11 skipped / 76 subtests passed / 7.17s**（本任务按要求**未重跑**，跳过数与 subtest 数未独立复现）。
- **独立佐证**：当前 `tests/` 28 个文件共 **388** 个 `def test_`（除 8 个文件外，每文件 “pytest nodeids 并集数 == def 数”，说明无参数化），正好等于 377+11 → 与 Lead 的汇总自洽。
- 关键陷阱：`.pytest_cache/v/cache/nodeids`（01:25:35，425 条）**不是本次收集数**。pytest 的 `NFPlugin` 以旧缓存为种子再 `update`（uv 缓存中 `_pytest/cacheprovider.py` L439/L459/L475），是**跨运行只增不减的并集**。425 = 388 当前 + 37 个已消失的历史 id（按文件：`test_realtime` 61→46、`test_online_points` 42→34、`test_linux_bot` 36→31、`test_points` 78→75、`test_linux_native` 16→14、`test_member_changes` 7→5、`test_bot_queries` 34→33、`test_native_receiver` 14→13）。任何人用 425 当“用例总数”都会错。
- +1 漂移调查（文档 L144 记 376 passed，现测 377；skipped/subtests 完全相同 → 净增 1 个**通过**用例）：
  1. 文档时间戳之后被改动的测试文件**只有** `tests/test_linux_bot.py`（01:24:23）；其余 27 个测试文件 mtime ≤ 2026-09-11 22:48（`test_points.py` 最近）。同窗口还改了 `src/wechat_group_stats/linux_bot.py`(01:24:11) 与 `config/群组简称表.csv`(01:25:58)。
  2. 该文件存在两份**编译快照**：`tests/__pycache__/test_linux_bot.cpython-314.pyc`（01:16:56）与 `...cpython-313-pytest-9.1.1.pyc`（01:24:30，即当前源）。字节串扫描显示**两份都是 31 个测试方法**，但 01:16 版有 `test_action_preflight_closes_only_stale_file_chooser`，当前源 L265 是 `test_action_preflight_closes_stale_chooser_and_large_search_window` → 01:24 那次改动是**改名 + 重写，净增 0**。
  3. nodeids 并集显示该文件历史上有 36 个 id，其中 5 个现在已不存在：上述旧名 + `test_dynamic_insider_room_also_scans_recent_sessions`、`test_exact_ui_remark_uses_sidebar_search_and_never_ctrl_f`、`test_original_tavern_numeric_name_also_scans_recent_sessions`、`test_wal_updates_and_rotations_preserve_incremental_cursor`（最后一个在 9/5 的 `test_linux_bot.cpython-312.pyc` 里已存在）→ 该文件整晚被反复重建（9/2 快照仅 2 个方法，9/5 仅 4 个，01:16 已达 31 个）。
  4. 结论（明确标注不确定性）：**文件级归属**可指向 `tests/test_linux_bot.py`（文档时间戳之后唯一被动过的测试文件）；**具体是哪个方法无法证实**——该文件未入 git、无历史、中间版本被覆盖，且并发会话仍在写它。不能排除的替代解释：文档 L144 的 376 是在 09-11 21:46(`test_realtime.py`)/22:48(`test_points.py`) 之前测的，那样 +1 属于这两个文件之一。**未确认**。
  5. 旁证：`.pytest_cache/v/cache/lastfailed`（00:37:38）里既有 `lib/wechat-ai/tests/*`（子模块，与 `tests/` 运行无关）又有 6 条 `tests/` 记录 → 该文件是“最近一次变动”而非干净全量结果；LFPlugin 只在集合变化时回写（`cacheprovider.py` L427-429）。
  6. 环境瑕疵：`tests/__pycache__/` 留有 `cpython-314` 字节码（`test_linux_bot`、`test_realtime`），而 `pyproject.toml` L10 为 `requires-python = ">=3.12,<3.14"` → 曾用 3.14 解释器跑过，来源未确认。

## 8. 风险与未确认项

- **未入库工作量巨大**：HEAD 停留在 08-31，74 个未跟踪文件覆盖全部新测试、实时/发布/Linux 模块和脚本，且**无远端**（`.git/config` 无 `[remote]`）→ 一次误删即不可恢复。`AGENTS.md` 自身也未跟踪。
- **文档漂移**：① 376 vs 377 测试计数；② 接手说明 L57 的 `data/linux/` 在本副本不存在；③ `AGENTS.md`/`CLAUDE.md` 仍把 Node `scripts/build_points_workbook.mjs` 描述为导出链一环，实际 PowerShell 已改走 `wechat-points-workbook`（`pyproject.toml` L21-22）。
- **交付链当前断**：`README-交付版.md` 缺失 → `scripts/build_delivery.py` L72/L76 必失败。
- **敏感面**：`.env`(443 B)、`data/`(1592 MiB)、`.runtime/`(1014 MiB，含生产 `.py` 快照、`production_known_hosts`、登录截图)、桌面 `server.txt`(57 B)。均已由 `.gitignore`/`.dockerignore` 排除（`.gitignore` L1-17；`.dockerignore` L1-11），但都在本机明文存在，交付 ZIP 只信任白名单。
- **环境假设**：venv CPython **3.13.14**（`requires-python` 3.12–3.13）、uv **0.11.8**、node **v25.2.1**、git **2.55.0.windows.2**；`uv.lock` 实测 **49** 个 `[[package]]`（与 Lead 的 “49 packages” 一致）。`uv lock --check` 与 `uv sync --locked --dry-run`(“Would make no changes”) 为 **Lead 实测、本次未复跑**（避免写 venv/缓存）；无 pytest 依赖意味着首次 `--with pytest` 需要网络或 uv 缓存。
- **并发扰动**：`src/wechat_group_stats/linux_bot.py`、`tests/test_linux_bot.py`、`config/群组简称表.csv` 与 `.runtime/` 正被另一会话改写，本文所有计数/mtime 在 01:26–01:32 之后就不可复现。
- **未确认清单**：+1 新增测试的具体方法名；文档 376 的测量时刻；`data/linux/` 是否只存在于生产端；生产 `/opt/wechat-points` 与本副本的差异（未 SSH、未比对）；11 skipped / 76 subtests 未独立复现。

## 9. 只读复核命令（Lead 可直接跑，均不写仓库）

```powershell
cd 'C:\Users\pinky\Desktop\WorkSpace\0-local\ai\codex\wechat'
git log --date=iso --pretty='%h|%ad|%s'          # 3 条；HEAD 807582e
git status --short | Measure-Object              # 96 条（01:30 快照）
git ls-files | Measure-Object                    # 41 个跟踪文件
git diff --stat HEAD -- tests/                   # 仅 3 个跟踪测试文件 +1716
Test-Path README-交付版.md, data\linux           # False / False（交付断点、文档漂移）
(Get-ChildItem tests -File -Filter *.py | ForEach-Object { (Select-String $_.FullName -Pattern '^\s*(async )?def test_').Count } | Measure-Object -Sum).Sum   # 388
& .venv\Scripts\python.exe -c "import json,collections;print(len(json.load(open('.pytest_cache/v/cache/nodeids',encoding='utf-8'))))"   # 425（并集，非本次收集数）
```

- 校验 pyc 代际（改名证据）：读取 `tests/__pycache__/test_linux_bot.cpython-314.pyc` 与 `...cpython-313-pytest-9.1.1.pyc` 的原始字节，正则 `test_[A-Za-z0-9_]{5,}` 比对方法名集合；3.14 的 `.pyc` 无法被 3.13 解释器的 `marshal` 反序列化（会报 `bad marshal data`），只能做字节级扫描。
- 校验并集语义：`C:\Users\pinky\AppData\Local\uv\cache\archive-v0\*\Lib\site-packages\_pytest\cacheprovider.py` 的 `NFPlugin`（L439/L459/L475）。
