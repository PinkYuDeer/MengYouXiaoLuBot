# 微信积分项目 · 上下文总览（初始化产物）

> 生成：2026-09-12 01:35（Asia/Shanghai）｜工作副本：`C:\Users\pinky\Desktop\WorkSpace\0-local\ai\codex\wechat`（分支 `linux`）
> 本次只做**只读梳理**：未修改任何源码、配置、数据库或 `.runtime`；未触碰生产服务器。
> 详细切片：`docs/archive/project-map-2026-09-12/01-core-analysis.md`、`02-realtime-and-linux-services.md`、`03-ingestion-and-hooks.md`、`04-ops-config-tests.md`

## 1. 这是什么

给一个炉石战棋社群做的**微信群消息采集 + 报分记分 + 排行榜发布**流水线：Linux 微信客户端 → 实时 Hook/采集插件 → SQLite → 积分/队长/活跃度分析 → Excel + 金山在线表 + 群内回执。

**生产 = 服务器 `/opt/wechat-points`（原生 systemd，无 Docker，目录无 `.git`）；本机 = Windows 测试/同步副本，默认只跑 `-LocalOnly`。** 本机永不作为生产回退。

## 2. 三层架构与边界

| 层 | 载体 | 职责 | 关键约束 |
|---|---|---|---|
| 采集 | `plugins/group-stats-plugin`（`group-stats-collector` entry point） | `handle_message` → 队列 → 后台线程写 `group_stats.db`；成员按 `member_refresh_seconds` 重读实时 `contact.db` protobuf | 唯一的库写入者；改插件后必须重装/重启（Linux 是 editable 安装，Docker 需 rebuild） |
| Hook（旁路） | `lib/wechat-rt-hook`（上游）+ `hooks/receiver/` | 落库**前**事件，仅作唤醒信号（`~/.local/share/wechat-rt/sock`） | **不是第二数据源**：`realtime.py:4042-4044` 注释明确"hook 先于 SQLite 落库、权威行是采集行" |
| 分析/发布 | `src/wechat_group_stats/` | 模板解析、身份解析、车次构建、去重、实时重算、工作簿、金山上传、群回执 | 分析以 `mode=ro` 打开 SQLite；发布串行（`publishing.lock`） |

启动器：`scripts/linux/*.sh` 都是**转发壳**（100–120 B），真正逻辑在 `src/wechat_group_stats/linux_service.py`（systemd 单元/组件）与 `linux_pipeline.py`（发布）；`setup.sh`（5 KB）是唯一有实质内容的安装脚本。

## 3. 实测环境基线（Lead 亲自复核）

| 项 | 结果 | 证据 |
|---|---|---|
| 依赖与环境 | uv 0.11.8；venv Python 3.13.14；node v25.2.1；git 2.55.0 | `uv lock --check` 解析 49 包；`uv sync --locked --dry-run` = "Would make no changes" |
| 测试 | **377 passed, 11 skipped, 76 subtests passed in 7.17s** | `PYTHONPATH=plugins/group-stats-plugin/src uv run --with pytest pytest tests -q` |
| 测试方法数 | 28 文件共 **388** `def test_` = 377 + 11 | AST 静态统计（Lead 与两名队友独立得到同一数字） |
| 配置可解析 | 4 个 CSV + 在线积分表.json 全部可解析；别名表 17 行、简称表 5 群（0/1/2/4/6）、赛季 S1–S3 | Python csv/json 解析 |
| CLI | `wechat-stats` 等 10 个 console script 已安装可用；插件包可 import | `uv run wechat-stats --help`、`.venv/Scripts/python.exe -c import ...` |
| 本机采集库 | `integrity_check=ok`；tables：groups 4 / group_members 923 / messages 32299 / recall_events 442 / member_events 481 / collector_meta 5 / recall_reconcile_requests 0 | `file:...?mode=ro` 只读查询（Lead 与 ingest-map 数字一致） |
| **本机库不是实时镜像** | `collector_database_ready='0'`（自 09-11 14:24 起）；`max(created_at)=2026-09-03 23:46:44`；29.6 MB 的 mtime 只是心跳 | `collector_meta` 表内容 |

## 4. 数据流

```text
Linux 微信客户端
  ├─ 实时 Hook（落库前事件）→ 仅唤醒 realtime 读取器
  └─ wechat-ai + group-stats-collector 插件
          ↓
data/wechat-ai/group_stats/group_stats.db   （分析端 mode=ro；撤回置 is_valid=0）
          ↓
points.py / realtime.py  →  data/linux/realtime-snapshots/<day>.json（日快照，积分表与队长表共用）
          ↓
outputs/points/*.xlsx（人工） + outputs/online/*.xlsx（发布源） + 群回执 + 金山文档
```

## 5. 子系统索引（4 份切片文档）

| 切片 | 覆盖 | 最关键结论 |
|---|---|---|
| [01-core-analysis](project-map-2026-09-12/01-core-analysis.md) | `points.py`(3082 行)/`stats_cli.py`/`workbook_cli.py`/`rooms.py` + 4 份 config | 模板类型由 8 行决定而非标题；身份阶梯 `confirmed_alias`/`room_id_exact`=1.0，昵称精确但**无战网 ID 不计分**；`车NN` 每次重排不稳定；三趟去重均保留最新 |
| [02-realtime-and-linux-services](project-map-2026-09-12/02-realtime-and-linux-services.md) | `realtime.py`(4097 行)/`linux_service.py`/`linux_pipeline.py`/`online_points.py`/`captain_points.py`/`linux_bot.py` + linux_service.toml | 按业务日 60 s 静默合并 + 串行发布 + flock 单写者；**`wechat-points-rt-hook.service` 本仓库不生成** |
| [03-ingestion-and-hooks](project-map-2026-09-12/03-ingestion-and-hooks.md) | 插件 `plugin.py`/`store.py`、`hooks/receiver`、`native_receiver.py`/`native_events.py`、采集库 | 7 张表与迁移；重启回填水位 `BACKFILL_OVERLAP_SECONDS=3600`；**profile 的 `from/to/content/timestamp` 为 null → Hook 事件内容为空**（需服务器核实） |
| [04-ops-config-tests](project-map-2026-09-12/04-ops-config-tests.md) | git 状态、Windows/Linux 分工、`scripts/` 全清单、交付打包、`server_ops.py`、测试 | 工作树 96 项未提交、无 git remote；**交付打包当前不可用**（缺 `README-交付版.md`） |

## 6. 接手文档核查（哪些说法与代码不符）

| 核查项 | 接手说明 | 实测 | 判定 |
|---|---|---|---|
| 分支/目录/配置/主程序清单 | §1/§3/§4/§5 | 逐项存在 | ✅ 一致 |
| §7 五个 systemd 单元 | 列 5 个（含 rt-hook） | `linux_service.py:71-171` 生成 xvfb/desktop/wechat/bot/keyring/vnc/web/realtime/publish(.timer)/activity(.timer)/login-watch(.timer)；**无 rt-hook** | ⚠️ rt-hook 应为服务器手工/额外单元，本地无法验证 |
| §10 测试结果 376 passed | 376 | 377 passed, 11 skipped, 76 subtests | ⚠️ 漂移 +1（`tests/test_linux_bot.py` 01:24 仍在被改，未能精确归因） |
| `AGENTS.md` 候选提及 | 只需 `@隐蔽之裤#566925` | `points.py:23-35` 同时接受 `@萌友小鹿机器人`，且有 2026-09-03/04 切换 hold | ⚠️ 文档过期 |
| `AGENTS.md` Excel 链路 | Node `build_points_workbook.mjs` | `export_points_excel.ps1:154` 调 `wechat-points-workbook`（Python） | ⚠️ 文档过期 |
| §4 `data/linux/` | 实时状态/通知记录 | 本机不存在（服务器态，符合预期） | ℹ️ 正常 |
| "分析端只读打开" | §6 | 例外：`stats_cli.py:340-352` 会**写** `recall_reconcile_requests`；`status` 会回写 `群组简称表.csv`（L282-287） | ⚠️ 需修正措辞 |
| 消息 ID 19 位 | Gotchas | 实际 15–19 位均有（19 位占多数） | ⚠️ 文档过度概括 |

## 7. 风险清单（按严重度）

1. **交付打包当前不可用**：`scripts/build_delivery.py:72,76` 以 `resolve(strict=True)` 要求 `README-交付版.md`，该文件不存在 → 打包必然失败。
2. **几乎全部工作未版本化**：分支 `linux` 仅 3 个提交（HEAD `807582e`，08-31），96 项 dirty（74 未跟踪 / 21 修改 / 1 删除），`.git/config` 无 remote；`AGENTS.md`、`docs/`、`hooks/`、`scripts/linux/` 都是未跟踪状态。
3. **"只读"命令会写盘**：召回复核写采集库、`status`/`points` 回写 CSV（排序+utf-8-sig 重写，注释与额外列会丢失）。
4. **Hook 事件内容为空**：`hooks/receiver/profiles/wechat-4.1.13.9-x86_64.json:20-23` 的 `from/to/content/timestamp=null`，`agent.js` 只会发出空房间/发送者/正文；生产是否使用不同 profile 未确认。
5. **本机库会误导判断**：`collector_database_ready='0'`、最新消息停在 09-03；不能凭本机库判断线上采集是否正常。
6. **并发写入**：本工作区另有会话在持续工作（01:32 仍在写 `.runtime/codex_send_sidebar_probe.py`，01:24/01:25 改过 `linux_bot.py`、`tests/test_linux_bot.py`、`config/群组简称表.csv`），并正在生产服务器跑 Ctrl+F 群定位 RPA 探测。**本次已按用户决定全程只读，未与之竞争。**
7. **`car NN` 不稳定**：车号按 `car_timestamp` 每次分析重排，外部引用不要以 `车NN` 为键。
8. **Excel 占用会无限重试**：`workbook_cli.py:979-997` 每秒重试直到文件释放，定时任务可能长时间挂起。

## 8. 就绪度结论

- ✅ **本机开发/测试就绪**：依赖已同步、无锁文件漂移、全量测试全绿（7 秒）、CLI 与配置可用。
- ✅ **上下文已加载**：架构、数据流、模块地图、配置契约、测试分布、systemd 拓扑均有证据化落盘。
- ⛔ **暂不具备"开工改代码"的条件**：唯一原因是工作区存在并发写入会话（用户已决定此阶段只读）。
- ⚠️ 生产一致性未验证（按只读约束，服务器 `/opt/wechat-points` 与 `server.txt` 均未使用）。

## 9. 后续可选工作队列（待用户指定）

1. **补齐交付链**：补 `README-交付版.md` 或放宽 `build_delivery.py` 的 strict 解析（1 处，小改动 + 测试）。
2. **版本化基线**：把 96 项未提交工作整理成一次提交（需先确认并发会话已停下）。
3. **Hook profile 补全**：在服务器核实 `from/to/content/timestamp` 偏移与 rt-hook 单元 `ExecStart`。
4. **纠正接手文档漂移**：提及规则、Excel 链路、rt-hook、`data/linux`、19 位消息 ID、只读措辞。
5. **生产同步核对**：等授权后按接手说明 §10 流程比较本机与服务器文件。
