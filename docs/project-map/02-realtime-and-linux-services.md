# 02 · 实时服务与 Linux 运行层地图

> 只读测绘（Windows 测试副本，分支 `linux`）。生产在 `/opt/wechat-points`，本页不修改任何代码/服务。
> 测绘时的版本指纹：`realtime.py` 4097 行 sha256 `637CAA40…`(mtime 2026-09-11 23:07)、`linux_service.py` 501 `2E8A679D…`、`linux_config.py` 159、`linux_pipeline.py` 776、`online_points.py` 2758、`captain_points.py` 616、`config/linux_service.toml` 57 `516172DF…`、`config/在线积分表.json` 54 `99D41E43…`。
> **观测到的漂移**：`linux_bot.py`(1779 行, sha256 `7351241D…`, mtime 2026-09-12 01:24)、`tests/test_linux_bot.py`(918, `0D8346DA…`)、`config/群组简称表.csv`(6 行, `D9FD0CEB…`) 正被另一会话编辑；本页引用的 `linux_bot.py` 行号仅对上述哈希成立，可能已漂移。
> `data/linux/`、`.runtime/` 在本副本中**不存在**（已列举）；下文列出的实时状态文件均为生产服务器产物，本副本无法核实其内容。

## 1. 模块清单与入口

| 模块 | 行 | 入口 / main() | 职责 |
|---|---|---|---|
| `src/wechat_group_stats/realtime.py` | 4097 | `main()` L4060；子命令 `bootstrap\|serve\|status` L4052 | 实时事件摄入、合并重算、上传、群回复、定时公告、回执核验 |
| `linux_bot.py` | 1779 | `main()` L1738 | 不修改 `lib/` 的 Linux 兼容层：数据库密钥、OCR、窗口/群搜索、群接龙、RPA 发送 |
| `linux_service.py` | 501 | `main()` L388；`component()` L356 | systemd 单元生成/安装、X/VNC/WeChat/keyring 组件启动、kdocs 登录、doctor |
| `linux_config.py` | 159 | — | `config/linux_service.toml` 校验（`load_settings` L55）、通知目标校验 L18、原子写 JSON L132 |
| `linux_pipeline.py` | 776 | `main()` L739；`publish()` L528 | 发布编排：归档→积分→明细→成员变动→车夫→上传→异常清单/通知 |
| `linux_keyring.py` | 114 | — | 只向已运行的 Secret Service 发送解锁（`keyring_unlocked` L35、`unlock_login_keyring` L87） |
| `login_watch.py` | 242 | `main()` L213；`check_once` L164 | 每轮只读探测登录窗口，连续两次离线后邮件告警（含二维码） |
| `notifications.py` | 200 | `notify_anomalies` L140 | 精确群匹配、异常文字/附件、最多一次（at-most-once）发送记录 |
| `online_points.py` | 2758 | `main()` L2739；`run()` L2361 | 积分官方发布源工作簿生成 + 金山覆盖上传 |
| `captain_points.py` | 616 | `main()` L600；`run()` L403 | 队长开车统计发布源工作簿生成 + 上传 |
| `activity_stats.py` | 559 | `main()` L527 | 活跃度工作簿（`SHEETS` 4 表 L29），可选发内幕群 L550-555 |
| `activity_delivery.py` | 61 | `deliver_activity` L18 | 活跃度 Excel 发到固定内幕群 + 当天去重 |
| `member_changes.py` | 584 | `main()` L551 | 成员变动工作簿（`SHEETS=("按日汇总","退群名单")` L29），退群需连续两次缺失 |
| `online_config.py` | 77 | — | `scheduled_extra_rooms` 校验（L15）与读取（L62） |
| `recall_sync.py` | 111 | `request_recall_reconcile` L18 | 向采集库写入撤回复核请求并轮询结果（**非只读**，见 §7） |
| `scripts/linux/run.sh` | 20 | — | 统一入口：`publish\|export`→`linux_pipeline`，其余→`linux_service`（L15-21） |

其余脚本都是 `run.sh` 的一行转发：`publish_points_online.sh`→`publish`、`export_points_excel.sh`→`export`、`install_services.sh`→`install-services`、`kdocs_login.sh`→`kdocs-login`、`start_collector.sh`/`stop_collector.sh`→`start`/`stop`。`setup.sh`(98 行) 装依赖并在最后调用 `run.sh install-services`。

## 2. 实时循环（`realtime.py serve`，L3784-4047）

**2.1 事件摄入**（`read_new_events` L890）
- 两个稳定水位：`messages.rowid > state["message_rowid"]`（L919-927）与 `recall_events.rowid > state["recall_rowid"]`（L928-934）；游标只前进到最后一行（L1044-1048）。
- 过滤：`local_type in (1,2)` L938；NFKC 归一化 L940-941；`is_self_sent` 的机器人自发消息永不进入计分或查询（L984-990，避免回执自我审查）。
- 撤回事件仅在原文含报分提及、或消息键已存在于 `processed_messages`/pending 时才生成（L1020-1029）——所以微信覆盖原文后仍能识别撤回。
- 唤醒：`NativeHookWakeup` 连 `~/.local/share/wechat-rt/sock`（`NATIVE_HOOK_SOCKET` L86；可用 `WECHAT_RT_HOOK_SOCKET` 覆盖 L3827），收到换行即唤醒；socket 缺失自动退回轮询（L123-146）。唤醒后固定 `time.sleep(0.30)` 等采集库落盘（L87、L4045）。
- 轮询周期 `realtime.poll_seconds`（默认 1 s，配置 L37）→ `hook_wakeup.wait(...)` L4041。

**2.2 合并 / 静默窗口**
- `enqueue_events` L1116：按事件**业务日**分组（L1125-1127），同一日的**所有**批次 `due_at = now + settle_seconds`（L1129-1132）——所有托管群共用一个日工作簿，因此任一报分/撤回都重启整天的静默窗口。
- 批次键 = `"{day}\0{room}"`（L424）；事件按 `(kind, room, message_key)` 去重合并（L440-461）。
- 触发条件：`due_batches` 非空 **且** `now - last_published_at >= minimum_publish_interval_seconds`（L3960-3973）。到期后合并该日**全部**批次为一个请求（L3979-3995）。
- 失败退避：`PublishBusy` → `due_at = now + retry_seconds`（L4012-4015）；其他异常 → `attempts += 1` 且同样顺延（L4016-4020），并即时向通知群发一条 `实时分析失败`（L4021-4027，`_error_anomaly` L3728）。
- 成功：删除该日批次、`last_published_at = now`（L4034-4037）。
- 配置/别名/赛季/群表变化也会入队一个 `config` 事件（启动时 L3818-3826，循环中每次比对指纹 L3839-3853；输入清单 `scoring_input_paths` L757）。
- 每轮还做定时公告与回执核验：`send_due_scheduled_messages` L3948、`verify_feedback_deliveries` L3862。

**2.3 重算 + 上传**（`_publish_phase` L3533 → `publish_day` L1356）
1. `publishing_lock()` 排他 flock `.runtime/linux/publishing.lock`（L3545；`linux_pipeline.py` L35-52），非等待模式冲突即 `PublishBusy`（L3598-3600）。
2. `require_live_collector(verify_mirror=False)`：校验 bot 运行、数据库可用、插件 `GroupStatsCollectorPlugin` 存在、采集线程心跳新鲜（`linux_pipeline.py` L94-126），并取“重启纪元”（`_collector_epoch` L59-91）。
3. 全量镜像核对每 `DEEP_MIRROR_VERIFY_INTERVAL_SECONDS = 300` s 一次（L74），按 `(database, rooms)` + 纪元做 TTL（L78、L3559-3580）；核对抛错时清掉 TTL 强制下次全量（L3571-3575）。
4. `online_points.run(--local-authoritative, --date, --trust?)`（L1393-1407），回调捕获当日分析快照与赛季排行榜。
5. `write_day_snapshot` → `data/linux/realtime-snapshots/<day>.json`（L1413-1418；`write_day_snapshot` L784-825，含 `input_watermark`、`input_digest`、`result_digest`、契约校验 `assert_analysis_contract` L792）。
6. 车夫表复用同一份当日快照、`reconcile=False`（L1432-1436）——不再重复撤回复核。

**2.4 收尾 / 回复**（`_finalize_phase` L3613-3693）
- 写入 `processed_messages`、`leaderboard_snapshots`、`input_digest`、`day_snapshots`（保留最近 120 天 L3656），先 `write_json(state_path)` 再发消息（L3646-3660）。
- 完成回执 `send_completion_feedback` L3663：原报分群收**不带来源标注、不含场均分**的精简版（`include_average=False` L3163），内幕群收带 `【来源：<群>】` 的详细版（L3166-3175、L3176-3188）；均不 @。`
- 即时“已收到/撤回”提示 `send_immediate_feedback` L2896：从 `received_pool`/`recall_pool` 不重复抽文案（L2926-2932），仅在**唯一确认群昵称**时原生 @（传 `sender_mention_name` L2955；`_safe_sender_mention_name` L840）。内幕群自己的报分不发“已收到”（L2915-2925）。
- 异常 `_event_anomalies` L1440：纯撤回、纯 config 事件不算异常（L1443-1446）；待确认车 / 报分对象异常 / 队长为空 / 队长待确认 / 报分未形成车次（跳过 `recalled` L1504-1505）/ 重复列；只发文字不发附件（`_send_anomalies` L3500-3530）。
- 发送幂等：`_send_text_attempt` L2703 先写 `feedback_attempts[key]={"status":"uncertain"}` 再发（L2732-2736），失败不自动重发；发前做 `dry_run` 目标 + 群类型校验（L2722-2729）与“稳定群名唯一性”预检（L2730、`_preflight_stable_room_search` L2555-2593）。
- 落点核验 `verify_feedback_deliveries` L2596：延迟 20 s 后（L67）比对 `is_self_sent` 行的文本摘要（含 `@昵称\u2005` 等原生形式 L2523-2537），判定 `confirmed`/`misrouted`/`unverified`（L2669-2691，超时 120 s L68），**从不自动重发**（L2603-2609）。

**2.5 定时公告**（`due_scheduled_messages` L3204 / `send_due_scheduled_messages` L3381）
- 命中窗口为时刻起 5 分钟（L3223），同一 mark 只发一次（`feedback_classifications` 检查 L3221）。
- 逐群静默门禁：`SCHEDULED_MINIMUM_USER_MESSAGES = 10`（L3238），从持久水位 `scheduled_announcements` 起统计 `created_at > sent_at`、`sender_username<>''`、`is_self_sent=0` 的用户消息（L3286-3317）；首次启用只建基线并跳过（L3341-3348），缺字段时 fail-closed（L3301-3305）。
- 收件人 = 计分群 + `scheduled_extra_rooms`（`scheduled_recipient_rows` L3241-3268），仅在 `scheduled_destination="managed_rooms"` 时生效（L3399）。
- 完成后按 RPA 成功时刻回写水位（`_record_scheduled_announcement` L3366-3378）。

**2.6 持久状态与幂等文件**

| 文件 | 定义 | 用途 |
|---|---|---|
| `data/linux/realtime-state.json` | L60 | 主状态（schema 2 L64：水位、pending、inflight、attempts、水位/公告/异常去重） |
| `data/linux/realtime-pinned-content.json` | L61 | 内幕群“更新置顶”覆盖内容（读取时覆盖 scheduled 正文 L660-670） |
| `data/linux/realtime-notification-attempts.json` | L62（`NOTICE_STATE`，`_send_anomalies` L3514） | 异常通知最多一次记录 |
| `data/linux/realtime-snapshots/<day>.json` | L63 | 当日分析快照（正式表与车夫表共用） |
| `data/linux/notification-attempts.json` | `linux_pipeline.py` L704 | 发布流程异常通知去重 |
| `data/linux/activity-delivery.json`(+`.lock`) | `activity_stats.py` L554 / `activity_delivery.py` L30-33 | 活跃度附件当天发送一次；崩溃留锁不重发 |
| `.runtime/linux/publishing.lock` | `linux_pipeline.py` L37 | 全局单写者锁 |
| `.runtime/linux/login-email-state.json`、`login-watch.lock` | `login_watch.py` L172、L227 | 离线计数/冷却；进程级互斥 |

- 状态装载严格校验并自动修复：v1 `pending` 迁移为按群批次（L585-626、`_migrate_pending_v1` L464），`inflight` 恢复时把批次立刻置为到期（`_recover_inflight` L571-582）。

## 3. systemd 单元

`build_units()`（`linux_service.py` L49-172）生成的单元：`xvfb/desktop/wechat/bot/keyring/vnc/web`（L80-99）、`wechat-points.target`（L100-106）、`-realtime.service`（L107-119）、`-publish.service`+`.timer`（L120-138）、`-activity.service`+`.timer`（L147-159）、`-login-watch.service`+`.timer`（L161-171）。

| 交接文档中的单元 | 实际 ExecStart | 重启语义 |
|---|---|---|
| `wechat-points-wechat.service` | `/usr/bin/wechat`（`linux_service.py` L372） | `Restart=on-failure`；只有换号/掉线/升级微信才动，需手机确认（README-Linux L160）。 |
| `wechat-points-bot.service` | `.venv-bot/bin/python -m wechat_group_stats.linux_bot --config data/wechat-ai/native-config.yaml`（L373-374） | 改插件/适配/采集群后**只**重启它（README-Linux L158）；带 `BindPaths=data/wechat-ai:/config` 与 `CAP_SYS_PTRACE`（L85-86）。 |
| `wechat-points-rt-hook.service` | **本仓库未生成**（`build_units` 无 rt-hook；全仓 `*.sh`/`*.md` 均无该单元名） | 实时侧只消费其 socket（`realtime.py` L86、L3827）。参考实现 `lib/wechat-rt-hook/start_receiver.sh` 用 flock 保证单实例并以 `FOREGROUND=1` 适配 systemd（L29-38、L109-113）。→ **未确认/unknown：该单元由服务器手工维护，本副本无法核实其单元文件。** |
| `wechat-points-realtime.service` | `.venv/bin/python -m wechat_group_stats.realtime serve`（L117） | `Restart=always`、`RestartSec=15`（L115）；只 `Wants=`（非 `Requires=`）bot/keyring，故意重启采集不会连带停掉它（L110-112）。 |
| `wechat-points-keyring.service` | `gnome-keyring-daemon --foreground --components=secrets --control-directory=.runtime/linux/wechat-keyring`（L375-376） | `Restart=on-failure`；不要删密钥链。CentOS 首次建链“密码已接受但不可用”时按 README-Linux L152-153 重启本服务。 |

- 安装路径：`bash scripts/linux/run.sh install-services` → `linux_service.main` L413-436：以 `.venv-bot/bin/python` 跑 `prepare`（L416），单元写到 `.runtime/linux/units`（L250-253）再 `install -m 0644` 到 `/etc/systemd/system`，`loginctl enable-linger`、`daemon-reload`、`enable wechat-points.target`，并按配置 `enable/disable --now` 三个 timer（L424-429）、按 `[realtime].enabled` enable/disable realtime（L430-435）。**安装不等于授权启动 GUI/登录链**（L431-432）。
- `component()` L356-385 除 xvfb/keyring 外都先等 X display 就绪（最多 30 s，L360-367）；`login` 只 `systemctl start wechat-points-wechat.service` + `-web.service` 打开 VNC（L451-462），`close-login` 停 vnc/web（L463-464）。
- `[schedule].enabled=false` 时 `wechat-points-publish.timer` 必须为 disabled/inactive（README-Linux L97-117）；日常积分由实时服务产生。

## 4. 配置契约

**`config/linux_service.toml`（57 行，全部键）**

| 键 | 当前值 | 消费者 / 校验 |
|---|---|---|
| `runtime.display` | `:99` | `component()` Xvfb/openbox/x11vnc（L369-380）；校验 `linux_config.py` L63-64 |
| `runtime.screen` | `1920x1916x24` | Xvfb `-screen 0`（L369） |
| `runtime.mcp_port` | `8100` | `prepare` 写 `mcp.port`、`MCP_PORT`、`WECHAT_AI_MCP_URL`（L213、L239-241）；三端口必须互异 L67-71 |
| `runtime.vnc_port` / `web_port` | `5901` / `6080` | x11vnc `-rfbport`、websockify 反向代理（L377-381） |
| `runtime.wechat_data_root` | `""`（空→`~/xwechat_files`） | `prepare` 写 `database.xwechat_files_root`（L182-210） |
| `schedule.enabled` | `false` | install-services 启停 publish.timer（L424-425）；`publish --scheduled` 直接跳过（`linux_pipeline.py` L532） |
| `schedule.time` / `timezone` | `00:00:01` / `Asia/Shanghai` | `OnCalendar=*-*-* <time> <tz>`（L135）；校验 L72-76 |
| `schedule.trust` / `upload` / `rooms` | `true` / `true` / `[]` | 仅 `--scheduled` 时作为 trust/local_only/room 默认（`linux_pipeline.py` L535-537） |
| `activity.enabled` | `true` | 启停 activity.timer（L426-427） |
| `activity.time` / `timezone` | `00:00:01` / `Asia/Shanghai` | `OnCalendar` + `Persistent=true`（L154-159，允许停机补跑） |
| `activity.trust` / `send_to_group` / `rooms` / `output` | `true` / `true` / `[]` / `outputs/activity/微信群成员活跃度统计.xlsx` | 拼 `activity_stats` 参数（L140-146）；output 必须项目内相对路径 L110-112 |
| `realtime.enabled` | `true` | target 的 `Wants`（L103）+ install enable/disable（L430-435）+ `serve` 早退（`realtime.py` L3793） |
| `realtime.trust` | `true` | `publish_day(trust=)`（L3761、L4004） |
| `realtime.send_ack` | `true` | 即时提示/机器人查询/定时公告/完成回执闸门（L3907、L3930、L3946、L4005） |
| `realtime.poll_seconds` | `1`（1..60） | `hook_wakeup.wait()`（L4041） |
| `realtime.settle_seconds` | `60`（15..600） | `enqueue_events(due_at)`（L3823、L3905） |
| `realtime.minimum_publish_interval_seconds` | `30`（30..1800） | 发布节流（L3972-3973） |
| `realtime.retry_seconds` | `60`（15..3600） | 冲突/失败顺延（L4014、L4020） |
| `notifications.enabled` | `true` | `notify_anomalies` 早退（`notifications.py` L146） |
| `notifications.recipient_type/name/username` | `chatroom` / `萌友小酒馆0群-内幕群丨关注值班表` / `45374759787@chatroom` | `notification_target` 强制固定群、`@chatroom` 正则、禁止同时配个人号（`linux_config.py` L18-39）；`resolve_recipient` 名称歧义即拒发（`notifications.py` L34-62） |
| `notifications.max_items` | `8`（1..20） | 文字条数上限（`notifications.py` L130 `min(max_items,3)`；实时文本 `realtime.py` L3516） |
| `login_email.enabled` | `false` | 启停 login-watch.timer（L428-429）+ `check_once` 早退（`login_watch.py` L168） |
| `login_email.recipient` | `356929932@qq.com` | 邮件 To（`login_watch.py` L51）；enabled 时必填 L124-128 |
| `login_email.interval_seconds` | `60`（30..3600） | `OnUnitActiveSec`（L169）+ 最短检查间隔（`login_watch.py` L182-183） |
| `login_email.cooldown_seconds` | `3600`（300..86400） | 冷却判定（`login_watch.py` L189） |

**`config/在线积分表.json` 的实时相关键**：`url`/`output`（正式积分文档 L2-3）、`captain_url`/`captain_output`（L4-5，首次新建时由 `captain_points._save_config_url` 回写，`linux_pipeline.py` L666）、`realtime_url`/`realtime_name`/`realtime_output`（L6-8，`realtime_target` L1258-1268；`save_realtime_target` L1271-1279 会**改写该配置文件**）、`realtime_messages.feedback_destination=source_and_notice`（L10，校验 L649-656）、`scheduled_destination=managed_rooms`（L11）、`scheduled_extra_rooms`（L12-17，`online_config.py` L15-59 + `realtime.py` L3256-3268 + 采集范围 `linux_service.py` L32-39）、`received_pool`/`completed_pool`/`recall_pool`（L18-38，每组 1..50 条 L638-648）、`scheduled[].id/times/intro_pool/content`（L39-52，`pinned_links` 固定 id L66；`content` 可被置顶覆盖文件或内幕群命令 `update_pinned_content` L1282-1309 同时改写配置与覆盖文件）。

## 5. 发布路径

- **两份发布源**：`outputs/online/炉石萌友小酒馆积分表-发布源.xlsx` 与 `outputs/online/炉石萌友小酒馆队长开车统计-发布源.xlsx`（`config/在线积分表.json` L3、L5）；本副本中两者都存在，但只有积分表有 `.state.json`（99 B，内容 `legacy_sha1`+`workbook_schema_version`）——**未确认：服务器端车夫表是否也有 `.state.json`**。
- `.state.json` 与 workbooks 同目录同基名（`online_points.py` L1148-1149），保存历史源 sha1、`cloud_baseline`（url+远端 sha1+本地签名，L1210-1232）；写入为临时文件 + `os.replace`（L1162-1170）。
- `online_points.run()`：默认统计**北京时间昨天**（L2367-2368）；日期必须落在某赛季内（L2371-2373）；`_select_rooms` 按 `群组简称表.csv` 的**简称**或房间 ID 匹配并自动去掉“群”后缀（L2319-2333）。`--local-only` 仍会用 `KdocsClient.file_info` 读取在线基准/历史日表（L2424-2446），只是跳过覆盖上传（L2702-2703）。保存采用 `.<name>.tmp.xlsx` + `_verify_workbook` + 可用时替换（L2684-2697），上传前比较 sha1（L2700-2710），`--force` 强制上传（L2704）。
- `linux_pipeline.publish()`：先 `archive_outputs` 把既有发布源、`.state.json`、`points-*-<day>.xlsx`、`异常清单-<day>.json`、`异常附件-<day>.zip` 追加进 `outputs/online/history/<day>.zip`（L129-144；同一天多次运行会以 `batch/` 前缀追加，本副本已有 2026-08-31…09-03 四个包）；随后积分→分群明细→成员变动→车夫（L589-637，复用当日快照避免重复分析），本地全部成功后才做上传前采集复核/密钥链检查/两份文档替换（L638-680），最后写 `异常清单-<day>.json` 并（有异常时）打包 `异常附件-<day>.zip`（L688-705）。`execute=not local_only and not --no-notify`（L704）。
- 金山客户端：`KdocsClient.find_executable` 优先 `KDOCS_CLI` 环境变量（由 `prepare` 写为 `.runtime/linux/bin/kdocs-cli`，`linux_service.py` L242），否则找 PATH（`online_points.py` L2054-2070）；调用超时/未登录给出显式提示且拒绝盲重试（L2088-2096）。Token 存在服务账户系统密钥链：上传前强制 `keyring_unlocked()`，未解锁即整体失败（`linux_pipeline.py` L649-652）。
- 命令行语义（`linux_pipeline.parser` L719-736，别名同时接受 PowerShell 风格）：`-Trust` 中高可信匹配（L726，与 `--strict` 互斥 L727）；`-LocalOnly` 不上传、不发异常通知（L728、L704）；`-Date` 业务日（L723）；`-Room` 可多值且可逗号分隔（L724 `nargs="+" action="extend"` + `room_values` L55-56），取值是 `群组简称表.csv` 的简称（本副本：`0/1/2/4/6`，`0` 是管理群）；`-Force` 强制上传（L730）；`--start/-Start`、`--end/-End`、`-WatchSeconds` 仅 `export` 可用，`publish` 会拒绝（L750-753）。

## 6. 测试覆盖（本副本静态统计；未运行测试，避免写入 `__pycache__`）

- 测试规模：`test_realtime.py` 1391 行、`test_linux_bot.py` 918、`test_online_points.py` 910、`test_bot_queries.py` 818、`test_notice_attachments.py` 342、`test_linux_native.py` 262、`test_native_receiver.py`、`test_native_events.py` 169、`test_captain_points.py` 183、`test_activity_stats.py` 218、`test_member_changes.py` 199、`test_linux_keyring.py` 155、`test_login_watch.py` 95、`test_group_notifications.py` 111、`test_activity_delivery.py` 72、`test_recall_sync.py` 95、`test_rt_hook_safety.py` 45。
- 实时循环/状态：`test_realtime.py::RealtimeEventTests::test_poll_detects_score_and_its_later_recall_and_advances_all_rows`(L204)、`::test_recall_is_detected_after_original_score_text_was_overwritten`(L314)、`::test_recall_is_detected_while_overwritten_score_is_still_pending`(L330)、`::test_settle_window_restarts_for_later_same_day_score`(L352)、`::test_new_room_event_restarts_the_shared_daily_window`(L365)、`::test_load_state_migrates_legacy_day_wide_batch_without_dropping_events`(L383)、`::test_state_contract_rejects_unknown_version`(L410)、`::test_day_snapshot_persists_contract_watermark_and_input_digest`(L456)。
- Hook 唤醒与镜像 TTL：`::NativeHookWakeupTests::test_event_line_wakes_waiter`(L54)、`::test_missing_socket_keeps_poll_timeout`(L72)、`::RealtimeMirrorCacheTests::test_changed_collector_epoch_invalidates_valid_ttl_entry`(L95)、`::test_missing_restart_epoch_is_fail_closed`(L116)。
- 群回复/幂等：`::RealtimeOutputTests::test_ack_is_durable_before_actual_send`(L581)、`::test_delivery_verifier_confirms_only_self_sent_expected_room`(L664)、`::test_delivery_verifier_marks_wrong_room_without_resend`(L738)、`::test_random_pool_never_repeats_the_previous_choice`(L726)、`::test_immediate_report_and_recall_mention_source_sender`(L938)、`::test_scored_recall_returns_recalculated_correction`(L998)、`::test_formal_delivery_has_no_preview_or_source_label`(L885)、`::test_mutable_room_suffix_requires_unique_prefix_preflight`(L600)、`::test_scheduled_announcement_requires_ten_new_messages_per_group`(L1275)、`::test_scheduled_message_is_due_once_inside_five_minute_window`(L1261)。
- 单元/配置：`test_linux_native.py::NativeConfigurationTests::test_native_units_are_private_and_nonroot`(L68)、`::test_realtime_replaces_points_schedule_and_activity_remains_enabled`(L37)、`::test_collector_includes_announcement_only_room_without_scoring_alias`(L23)、`::test_schedules_accept_legacy_minutes_and_preserve_seconds`(L57)、`::test_login_only_passes_known_one_time_link`(L117)、`::NoticeTests::test_scheduler_rejects_offline_database_and_missing_plugin`(L170)。
- 密钥链：`test_linux_keyring.py::KeyringTests::test_dbus_never_auto_activates_another_daemon`(L36)、`::test_protocol_utf8_password_and_partial_reply`(L44)、`::test_no_password_sent_to_wrong_process`(L68)；真机集成 `RealKeyringTests::test_first_create_wrong_password_and_reunlock_same_daemon`(L89) 仅在 `linux` 且 `WECHAT_TEST_KEYRING=1` 时运行（L86-87）。
- 登录邮件：`test_login_watch.py::LoginWatchTests::test_confirm_offline_and_limit_retries`(L39)、`::test_only_expected_fresh_qr_file_can_be_attached`(L64)、`::test_encrypted_smtp_contains_qr_and_no_secret`(L75)、`::test_plaintext_smtp_is_rejected`(L88)。
- 通知/交付：`test_group_notifications.py::GroupNoticeTests::test_missing_room_never_falls_back_to_person_or_same_name_room`(L46)、`::test_timeout_is_not_automatically_retried`(L96)；`test_activity_delivery.py::ActivityDeliveryTests::test_uncertain_result_never_retries_and_preflight_rejects_wrong_group`(L36)、`::test_cli_is_local_unless_sending_requested`(L66)。
- 采集/撤回复核：`test_recall_sync.py::RecallSyncTest::test_waits_for_live_collector_result`(L51)、`::test_skips_stale_collector_without_waiting`(L83)；`test_native_events.py::StreamTest::test_filters_rooms_and_deduplicates`(L128)、`::test_reports_bad_line_without_dying`(L142)。
- rt-hook 安全：`test_rt_hook_safety.py::RealtimeHookSafetyTests::test_agent_fails_closed_when_an_entry_is_already_instrumented`(L18)、`::test_start_script_enforces_one_receiver_without_killing_another`(L24)、`::test_start_script_can_run_in_foreground_under_systemd`(L30)、`::test_manifest_matches_every_listed_file`(L35)。
- **未覆盖 / 未确认**：没有测试真正安装 systemd 单元或断言 `wechat-points-rt-hook.service` 存在（该单元名在全仓无引用）；`serve` 主循环只通过打桩/单元函数验证，没有对着活库跑端到端；金山网络调用（`KdocsClient.call/replace/upload_new`）无测试；真实 `unlock_keyring` 交互式密码路径仅在 opt-in 集成测试；`scoring_reconcile_*`/`sender_reconcile_*` 等插件侧配置（`linux_service.py` L219-222）无对应单元测试；本副本 `data/linux/` 缺失，实时状态文件内容无法核实。

## 7. 风险与锋利边缘

1. **不要随意重启 `wechat-points-wechat.service`**：可能要求手机重新确认登录（README-Linux L160）；rt-hook 依赖已运行的微信进程（`start_receiver.sh` L71-75）。
2. **rt-hook 不可停机替换**：同一函数上挂两个 Frida session 再卸载会崩微信，脚本用 flock + 不覆盖启动（`start_receiver.sh` L29-38）。本仓库不生成该单元 → 生产单元内容未知。
3. **单写者约束**：所有发布/导出必须走 `.runtime/linux/publishing.lock`（`linux_pipeline.py` L35-52、`linux_pipeline.py` L756），`serve` 复用同一把锁（`realtime.py` L3545）；手工发布会与实时发布互斥（表现为 `PublishBusy` 顺延）。
4. **`recall_sync.request_recall_reconcile` 会写采集库**：L36 `sqlite3.connect(database_path, isolation_level=None)` + L71-78 `insert into recall_reconcile_requests`，与“分析端只读打开采集库”的约定不同；并发写与备份策略需按写连接对待。
5. **排序/顺序风险**：`settle_seconds` 是**按业务日全局**的（任一事件推迟整日发布，L1129-1132），`minimum_publish_interval_seconds` 会让新事件排队而非插队；撤回与报分同批合并后一次重算，完成回执依赖 `prior_outcomes`（L3634-3642）区分“已计分/未计分”。
6. **陈旧缓存规则**：镜像全量核对 TTL 300 s（L74），但采集器/插件重启纪元变化即失效（L78、`linux_pipeline.py` L59-91），核对失败会清 TTL 并阻塞下一次发布（L3571-3575）；`_INPUT_FILE_DIGESTS`/`_CAPTAIN_LEADERBOARD_CACHE` 按文件签名失效（L82-85、L2158-2162）——直接改配置却不改 mtime 的同步方式会读到旧摘要。
7. **写入配置文件的服务路径**：`realtime-bootstrap` 会新建实时文档并回写 `config/在线积分表.json`（L1349-1352）；内幕群“更新置顶”命令会同时改写该配置与 `data/linux/realtime-pinned-content.json`（L1301-1308）。同步/覆盖生产配置前必须先比对。
8. **日志/失败可见性**：`linux_pipeline.main` 与 `login_watch.main` 故意只打印异常类型（`linux_pipeline.py` L769-772、`login_watch.py` L235-238），排障要看 `outputs/online/异常清单-<day>.json` 与 journal，而不是只看退出码。`online_points.main` 同样只回显 message（L2752-2754）。
9. **通知不重发是刻意设计**：发送记录先落盘再发送（`notifications.py` L186-189、`realtime.py` L2732-2736、`activity_delivery.py` L50-52），超时/结果不明会留下 `uncertain`/`unverified` 且不自动重试，需要人工核查（README-Linux L144）。
10. **`scheduled_extra_rooms`（当前 3 群）只用于公告静默判定**：它会进入采集范围但**不**参与积分/车次/排行（`linux_service.py` L32-39、`online_config.py` L15-21）；改列表要跑 `install-services` 并只重启 `wechat-points-bot.service`（README-Linux L55）。
11. **密钥链与登录**：密钥链未解锁时不能上传（`linux_pipeline.py` L649-652），服务器重启后需 `unlock-keyring`（README-Linux L149）；`[login_email].enabled=true` 与 `[schedule].enabled=false` 是当前生产约定，两者都在 `install-services` 时被同步到 timer 状态（L424-429）。
