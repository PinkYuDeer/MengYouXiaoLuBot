# 03 · 消息摄入、插件与 Hook 地图

> 只读测绘（Windows 测试副本，分支 `linux`，HEAD `807582e` 2026-08-31）。生产在 `/opt/wechat-points`；本页只读源码与本机采集库，未改任何文件、未跑 Docker、未连服务器。
> 指纹（测绘时）：`plugin.py` 1073 行 `E142FBA745BB`(mtime 2026-09-10 21:45)｜`store.py` 954 `E3E2B1AA5E06`｜`revoke.py` 104 `9F882EC64A75`｜`backfill.py` 58 `E47E37CFEED7`｜`member_query.py` 23 `EC873A737F28`｜插件 `pyproject.toml` 19 `6FF9F8A1F3C8`｜`hooks/receiver/agent.js` 116 `51A88E58EC9A`｜`agent.js.new` 235 `545F1D64E798`｜`profiles/wechat-4.1.13.9-x86_64.json` 29 `7762FFF08A45`｜`probe_layout.py` 788 `1A39C7803A65`｜`probe_stash.py` 344 `4407425F7AAD`｜`probe_module.py` 41 `A9C63B87F693`｜`native_receiver.py` 1014 `DDBA48A456B5`｜`native_events.py` 249 `FA8DFDB7BB63`｜`collector_health.py` 70 `48BA3F36280D`｜`recall_sync.py` 111 `A5D26388438E`｜`cli.py` 151 `E8C7965246BF`｜`lib/wechat-ai/plugins/plugin_manager.py` 147 `F9EF65A35F87`｜`core/plugin_interface.py` 236 `753831AD3017`｜`lib/wechat-rt-hook/start_receiver.sh` 133 `72C2BCC10F39`｜采集库 `group_stats.db` 29,630,464 B `1E730779B205`(mtime 2026-09-12 00:56)。
> 漂移：`linux_bot.py`、`tests/test_linux_bot.py`、`config/群组简称表.csv` 正被另一会话编辑，本页不引用其行号；`docs/project-map/02-realtime-and-linux-services.md` 已覆盖 realtime/systemd 层，本页只写摄入侧。

## 0. 结论速览

- **权威摄入链**：wechat-ai（`.venv-bot`）内进程插件 `group-stats-collector` → `data/wechat-ai/group_stats/group_stats.db` → 分析端只读 SQL。证据：入口点 `plugins/group-stats-plugin/pyproject.toml:12-13`、上游发现 `lib/wechat-ai/src/wechat_ai_bot/plugins/plugin_manager.py:18,57-59,83-93,104-105`、生产插件配置生成 `src/wechat_group_stats/linux_service.py:216-229`、只读打开 `collector_health.py:32`。
- **Hook 不是第二数据源**：Frida 实时 Hook 只在微信解析消息后发 JSONL 事件（落库前），`realtime.py:90-96` 明说它只是低延迟唤醒信号、“所有计分和命令数据仍来自 durable 采集库”；实际接线 `NATIVE_HOOK_SOCKET = ~/.local/share/wechat-rt/sock`（`realtime.py:86,3827-3831,4041-4046`）。
- 撤回复核是**唯一**宿主→插件的命令通道：宿主写 `recall_reconcile_requests`（`recall_sync.py:71-78`），插件轮询并深查（`plugin.py:211/223,387-422`）。
- 本机采集库实测：`messages` 32,299 行、最新消息 `created_at=2026-09-03 23:46:44`、`recall_events` 442、`group_members` 923（两大群 490/231 活跃）、`integrity_check=ok`。mtime 2026-09-12 00:56 来自 `collector_meta.collector_heartbeat_at`（插件每 5 s 心跳，`plugin.py:203-205`），**不是**新消息。
- 本机副本 `messages` 表**缺 `is_self_sent` 列**：`store.py:221` 会在下次插件启动时 `alter table … add column`，说明此库早于该迁移。
- 注意：`hooks/receiver/profiles/…json` 的 `from/to/content/timestamp` 全为 `null` → 该 profile 只能定位 Hook 点与 msgId/msgType，`agent.js` 发出的 `roomId/senderId/content` 会是空串（见 §4.3，**未完成项**）。

## 1. 组件清单与权威路径

| 组件 | 运行位置 | 写采集库？ | 证据 |
|---|---|---|---|
| `wechat_group_stats_plugin`（`plugin.py`/`store.py`） | wechat-ai 进程内，入口点 `wechat_ai.plugins` | **是（唯一写入者）** | `plugins/group-stats-plugin/pyproject.toml:12-13`；`plugin_manager.py:57-59,83-93` |
| `lib/wechat-rt-hook` receiver（Frida） | 独立进程（服务器 `wechat-points-rt-hook.service`） | 否 | `lib/wechat-rt-hook/start_receiver.sh:20,109-117`；`realtime.py:86` 同路径 |
| `hooks/receiver/native_receiver.py` + `agent.js` + profile | 独立进程（本项目自研只读接收器） | 否 | `native_receiver.py:1-16,946`；`hooks/receiver/agent.js:112` |
| `src/wechat_group_stats/native_events.py` | 诊断消费端（`wechat-native-events watch/check`） | 否 | `native_events.py:24,207-245`；根 `pyproject.toml:28` |
| `collector_health.py` | 发布前门禁（读采集库） | 否（`mode=ro`） | `collector_health.py:12-27,32` |
| `recall_sync.py` | 发布/统计进程（**非只读**） | 写请求行 | `recall_sync.py:36,71-78` |
| `cli.py`（`wechat-acceptance`） | MCP 验收客户端 | 否 | `cli.py:65-72,99-108`（`send` 默认 dry-run） |

- 上游契约：插件类须继承 `Plugin`、实现 `handle_message`（`core/plugin_interface.py:114-150,209-222`）；配置按 `plugins.<entry-point 名>` 经 pydantic 校验（同上 `:130-150`；schema `plugin.py:53-78`）；同名配置块 `enabled:false` 会被跳过（`plugin_manager.py:71-77`）。
- 插件安装：Linux 生产用 editable 装进 `.venv-bot`（`scripts/linux/setup.sh:93-98`），改源码后重启 `wechat-points-bot.service`（`README-Linux.md:158`）；Docker 路径是构建期非 editable 安装，**必须 rebuild**（`docker/wechat-ai.Dockerfile:6-7`）。
- 生产插件配置由 `linux_service.py:187,204-229` 写入 `data/wechat-ai/native-config.yaml`；本副本**无**该文件，只有 Docker 时代的 `data/wechat-ai/config.yaml`（其 `group-stats-collector` 块列了 5 个 `target_rooms`，而库中只有 4 个群 → 配置与数据漂移，未核实服务器现状）。

## 2. 采集库 schema（`store.py:92-215` 一个 `executescript`）

| 表 | 关键列 | PK / 索引 | CREATE 位置 |
|---|---|---|---|
| `groups` | `room_username, display_name, owner_username, room_capacity, member_count, synced_at` | PK `room_username` | `store.py:95-102` |
| `group_members` | `room_nickname, global_nickname, remark, alias, avatar_url, member_state, active, first_seen_at, last_seen_at, missing_since_at, missing_sync_count, left_at` | PK `(room_username, member_username)`；`idx_group_members_room_name` | `:104-122` |
| `member_events` | `event_key, event_type(joined/rejoined/renamed/left), previous_*, occurred_at, detected_at, source` | PK `event_key`；`idx_member_events_room_time`、`idx_member_events_member_time` | `:124-141` |
| `messages` | `message_key, room_display_name, local_id, server_id, local_type, sort_seq, sender_username, sender_room_nickname, sender_global_nickname, sender_room_nickname_is_explicit, is_self_sent, content, raw_content, created_at, collected_at, is_valid, invalid_reason, recalled_at, recall_event_key, recall_actor_display_name, recall_match_method` | PK `(room_username, message_key)`；`idx_messages_valid_time`、`idx_messages_sender_time`、`idx_messages_room_name_time` | `:143-173` |
| `recall_events` | `event_server_id, event_local_id, actor_display_name, content, target_server_ids_json, raw_xml, occurred_at, collected_at, matched_message_key, match_method, match_confidence(unmatched/heuristic/exact)` | PK `(room_username, event_key)`；`idx_recall_events_time` | `:175-192` |
| `recall_reconcile_requests` | `request_id, room_username, start_at, end_at, requested_at, status(pending/completed/failed), checked_count, changed_count, error` | PK `request_id`；`idx_recall_reconcile_requests_status` | `:194-207` |
| `collector_meta` | `key, value(JSON), updated_at` | PK `key` | `:209-213` |

- 连接设置：`timeout=30`、`journal_mode=wal`、`synchronous=normal`（`store.py:83-86`）；写入方只有一个采集线程。
- 迁移：`_ensure_column` 补 `messages.sender_room_nickname_is_explicit`/`is_self_sent`、`group_members.missing_since_at`/`missing_sync_count`/`left_at`（`store.py:216-228,295-301`）；随后为老库补种 `legacy_snapshot` 成员事件（`:232-292`）。
- `message_key = server_id`，无 server id 时退回 `local:<local_id>`（`store.py:58-60`）；upsert 不会用空串覆盖已有发送者字段（`:557-584`）。
- 成员维护：缺 2 次才判离群 `MEMBER_LEAVE_CONFIRMATIONS = 2`（`store.py:77,410-461`）；曾用全局昵称兜底的消息在拿到明确群昵称后被**升级回填**（`:462-490`）。

## 3. 插件生命周期

1. **实例化即起线程**：`_worker` 与 `_member_query_worker` 两个 daemon 线程在 `__init__` 启动（`plugin.py:105-116`）；`bot` 由上游注入。
2. **`handle_message`**（`plugin.py:135-143`）：取 `message.room.username`，非目标群直接 return；只做快照入队（`_queue.put`），**不落库**。目标群为空列表表示全部（`:131-133`）。
3. **快照**（`plugin.py:145-191`）：群昵称优先取内存缓存 `_member_cache`，缺失时用 `contact.display_name`/全局昵称兜底，并记录 `sender_room_nickname_is_explicit`（`:161-166,188`）；`raw_content` 供撤回/补全用（`:171`）。
4. **drain 线程**（`plugin.py:193-229`）：`CollectorStore` 打开一次；每 5 s 写 `collector_heartbeat_at`（`:203-205`）；`queue.get(timeout=0.5)` 空转时做成员刷新/撤回复核/发送者重查（`:207-213`）；每条消息先做报分实时名单预检再落库（`:215-217`），异常只记日志不丢队列（`:218-221`）。
5. **就绪门禁**：`_database_ready()` 看 `bot.database_service.is_available`（`plugin.py:330-332`）；就绪变化写 `collector_meta.collector_database_ready`（`:334-338`）。
6. **首轮回填**：`_initialize_if_ready`（`:334-354`）在首次 ready 后 `_backfill`，再强制撤回复核+发送者重查，写 `backfill_completed_at`（`:350-354`）。
7. **回填/水位**：`backfill_limit=None/负数`=全历史（`plugin.py:59-61,776-790`），`0`=禁用；`backfill.py:9-58` 以 4096 起翻倍抓取，`created_after` 命中即停（`:43-55`）。重启后若已有 `backfill_completed_at` 且 limit 为 None，则从 `max(created_at) - BACKFILL_OVERLAP_SECONDS(3600)` 增量回查（`plugin.py:50,779-790`），`README-Linux.md:158` 与之一致；行反转为时间正序后逐条 upsert（`plugin.py:809-822`）。
8. **成员刷新**：默认 `member_refresh_seconds=300`（`plugin.py:58,430-443`）；`_sync_room`（`:526-613`）始终先读**实时** `contact/contact.db` 的 `chat_room` protobuf（`select * from chat_room where username = ? limit 1`，`:615-626`），缓存只在可用性兜底（`:635-640`）；`ChatRoomData` 成员为空视为瞬时快照并保留旧名单（`:557-565`）；每个成员再实时查 `contact`（`:642-662`）。
9. **群昵称 vs 全局昵称**：`room_nickname = ChatRoomData.members[].displayName`，`global_nickname = contact.nick_name`（`plugin.py:577-580`）；`active/left` 与改名事件写 `member_events`（`store.py:341-372,410-461`）。
10. **报分实时预检**：`_is_scoring_candidate` 用 NFKC + `SCORING_MENTION_RE`（含 `隐蔽之裤#566925`、`萌友小鹿机器人`，`plugin.py:41-43,445-452`）；`_refresh_scoring_room_if_stale` 只在“最近一次实时同步严格晚于本条消息时间”时放行，否则重试 2 次×0.25 s 强制实时同步（`plugin.py:44-45,470-524`）；失败仍入库供后续复核（`:519-524`）。
11. **发送者补齐**：`Name2Id` 映射（`select user_name from Name2Id where rowid = ?`，`plugin.py:699-703`）、`_enrich_message_sender`（`:718-772`）、周期性重查 `incomplete_sender_snapshots`（`store.py:605-640`；`plugin.py:933-995`，结果写 `collector_meta.sender_reconcile_last_result`）。

## 4. 实时 Hook 路径（落库前）

**4.1 `hooks/receiver/agent.js`（读-only Frida agent，116 行）**：IIFE 包裹避免污染 Frida 全局（`:3-5`）；配置由宿主注入 `globalThis.__WECHAT_RECEIVER_PROFILE__`（`:8`）；先校验 x86_64、模块已映射、目标地址可执行、`expectedBytes` 指令指纹（`:100-110`），指纹不符即 fail-closed；`Interceptor.attach` 后 `observe(this.context)`（`:112`），用原始 CPU 上下文取对象（`:69`）；读 msgId/msgType，从 `from`/`to` 推导 `roomId`/`senderId`（`@chatroom` 前后缀 + 内容首行 `wxid: \n` 前缀剥离，`:77-82`），时间戳可取自消息否则用观测时刻（`:83-92`）；所有读取都过 `readable()` 边界检查、字符串上限 65536（`:33-39,52`）；错误计数超 `hook.maxErrors` 自动 detach（`:22-31`）；`rpc.exports.status` 供宿主握手（`:113`）。

**4.2 profile JSON**（`hooks/receiver/profiles/wechat-4.1.13.9-x86_64.json`）：`target.module_path=/opt/wechat/wechat`、ELF `build_id=d16278a4…`（`:7-9`）；`hook.rva=0x61c1955`、`register=rdx`、`expectedBytes="44 8b 72 14"`（`:11-16`）；`layout.msgType=0x14`、`msgId=0x50`、libc++ string 链 `wrapperInner=0x08/stringLength=0x08/stringData=0x10`（`:17-28`）；`agent: "../agent.js"`（`:5`）。

**4.3 未完成项（重要）**：该 profile 的 `from/to/content/timestamp` 全为 `null`（`:20-23`）；`agent.js:44-45` 对 null 偏移直接返回空串，于是 `roomId/senderId/content` 恒为空，仅 msgId/msgType 有效；宿主 `normalize_event` 只强制 `msgId` 非空（`native_receiver.py:556-574`，测试 `tests/test_native_receiver.py:148-159` 明确允许空 room/sender/content）。`probe_layout.py`（docstring `:1-21`）与 `probe_stash.py`（`:1-18`）正是为“把偏移钉进 profile”而做的有界只读探针，说明该 profile 仍是 Hook 点骨架。`agent.js.new` 期待另一套 layout（`object/content/msgTypeField/sessionScan`），本副本**没有任何 profile 指向它** → 属开发分支代码。

**4.4 宿主 `native_receiver.py`（1014 行）**：profile 校验 `from_mapping`（`:133-194`）；只选唯一匹配主进程（`:293-327`）；不调用 `readelf`，自解析 ELF GNU build-id 并 fail-closed（`:363-417,420-432`）；TTL/LRU 去重（`msgId`，600 s / 20,000 条，`:45-46,435-473,804`）；有界队列 2048，满则丢最旧（`:44,476-511`）；`UnixJsonlBroadcaster` 拒绝替换活跃 socket、bind 后 `chmod 0600`、慢客户端丢弃（`:605-624,631,679-685`）；Frida 回调**绝不抛异常回注入进程**（`:775-811`）；profile 以 JSON 数据注入而非字符串拼接（`:835-845`）；attach 后 5 s 内等 `ready`，否则卸载并 detach（`:857-886`）；CLI 默认 socket `/tmp/wechat-native-receiver.sock`（`:946`），入口点见根 `pyproject.toml:35`。`native_events.py` 为消费端：必备字段（`:25`）、逐行 `parse_event`（`:33-46`）、去重键（`:49-57`）、断线指数退避重连（`:139-181`）、`watch/check` CLI（`:207-245`）。

**4.5 与 DB 采集路径的差异**：Hook 在微信进程内、消息刚解析时触发（落库前），不写任何库；DB 插件在 wechat-ai 回调/轮询后落库（post-persist），是唯一真相源。`realtime.py` 只把 UDS 上任意一行当作“有新消息”的唤醒（`:123-146`），随后仍 `sleep(0.30)` 等落盘并读采集库——代码注释原文：“The hook runs before SQLite persistence. A short bounded delay lets the authoritative collector row commit”（`realtime.py:4042-4044`，sleep 在 `:87,4045`）。`scripts/linux/verify_native_receiver.py` 用来核对两条路径：`mode=ro` 打开采集库（`:53`），按 `msgId` 精确或“房间+内容前缀+±180 s”匹配（`:78-93`），输出事件→落库延迟分位（`:136-146`）。
> 未确认：服务器 `wechat-points-rt-hook.service` 的 `ExecStart` 在本副本查不到（`linux_service.py` 只生成 xvfb/desktop/wechat/bot/realtime/keyring/publish/activity/login-watch 单元，无 rt-hook；`hooks/receiver/` 内也没有启动脚本/清单）。socket 路径一致指向 `lib/wechat-rt-hook`，但需在服务器 `systemctl cat` 核实。

## 5. 撤回端到端

1. 系统消息（`local_type == MessageType.System == 10000`，`lib/wechat-ai/.../message_classes.py:35`）经 `_recall_snapshot` 解析（`plugin.py:832-848`），`parse_recall` 同时支持 JSON(`sysmsg.@type=revokemsg`) 与 XML 两种载荷，演员名按 `"X" 撤回了一条消息` 两种正则提取，目标 ID 取 `newmsgid/oldmsgid/msgid/svrid/serverid` 去重（`revoke.py:18-22,52-104`）。
2. `_store_message`（`plugin.py:850-883`）先判断**原地改写**：同一 `message_key` 已存在且原类型不是 System（Linux 微信会把原行改写成 10000），此时**不覆盖**（保留原文），改为按精确 key 记撤回（`:857-873`）；否则先 upsert 再记撤回。
3. `record_recall`（`store.py:762-920`）匹配顺序：精确 key → `server_id`（`is_valid=1 and local_type != 10000`）→ `group_members` 唯一同名者 + `recall_match_window_seconds` 窗口内最新一条（`unique_actor_latest`）→ 群昵称唯一候选（`room_nickname_only_candidate`）（`:781-854`）；命中即 `is_valid=0, invalid_reason='recalled', recalled_at, recall_event_key, recall_actor_display_name, recall_match_method`（`:857-877`）；无论是否命中都 upsert `recall_events`（`:878-914`）；已匹配过的同一 `event_key` 直接返回不再改（`:769-775`）。
4. 兜底复核：每 `recall_reconcile_seconds`(15 s) 重放最近 200 条系统消息；每 `scoring_reconcile_seconds`(60 s) 对 `valid_scoring_server_ids`（内容含 `566925`/`萌友小鹿机器人` 的有效文本行，`store.py:678-721`）按 `server_id` 回源深查（`plugin.py:997-1073,356-385`）。
5. 跨进程请求：宿主 `request_recall_reconcile` 写入 pending 行并轮询（`recall_sync.py:18-101`，超时/心跳/`collector_database_ready` 三重门禁 `:43-52`）；调用方 `stats_cli.py:341`、`online_points.py:2402`、`captain_points.py:433`；插件 `_process_recall_reconcile_requests` 按 `start_at/end_at` 深查并回写 `checked_count/changed_count/error`（`plugin.py:387-422`，`store.py:723-760`）。

## 6. 本机采集库实测（只读，2026-09-12 01:3x）

打开方式（`.venv/Scripts/python.exe`，`?mode=ro`，未复制/未 VACUUM）：
`sqlite3.connect(pathlib.Path(db).resolve().as_uri() + "?mode=ro", uri=True)`；`pragma integrity_check` → `ok`；`page_count=7234`、`page_size=4096` → 7234×4096 = 29,630,464 B（与文件大小一致，`freelist_count=0`）。

| 表 | 行数 | 备注 SQL |
|---|---|---|
| `groups` | 4 | `select count(*) from groups` |
| `group_members` | 923（活跃 778） | `select sum(active), count(*) from group_members` |
| `messages` | 32299 | `select count(*), min(created_at), max(created_at), max(rowid), max(local_id) from messages` |
| `recall_events` | 442 | `select count(*) from recall_events` |
| `member_events` | 481（joined 336 / left 145，source 全为 `legacy_snapshot`） | `select event_type, count(*), source from member_events group by 1,2` |
| `collector_meta` | 5 | `select key, value, updated_at from collector_meta` |
| `recall_reconcile_requests` | 0 | `select count(*) from recall_reconcile_requests` |

- 群与成员（`select room_username, display_name, member_count from groups`；`sum(active)/count(*)`）：`49288330907@chatroom` 490 活跃/598 历史、`48872334474@chatroom` 231/268、`45702448107@chatroom` 38/38、`45374759787@chatroom` 19/19。任务中“490/231 成员房”即前两个群。
- 消息分布：`select room_username, count(*), max(created_at), sum(is_valid) from messages group by 1` → 16764（invalid 204）、14517（196）、514（1）、504（2）；按日 `date(created_at,'unixepoch','+8 hours')`：08-30 913 / 08-31 7536 / 09-01 8256 / 09-02 8376 / 09-03 7218。
- 最大坐标：`max(created_at)=1788450404` = **2026-09-03 23:46:44**（`45702448107@chatroom`，`local_type=1`）；`max(rowid)=32299`；`max(local_id)=19725`；`max(collected_at)=1788450409` = 23:46:49。
- `message_key` 与 `server_id` 逐行相等（`select count(*) from messages where message_key != server_id` → 0），无 `local:` 键行；但 `server_id` **并非全为 19 位**：19 位 28842、18 位 3096、17 位 314、16 位 43、15 位 4。AGENTS.md“消息 ID 为 19 位”只对 89.3% 成立，写工作簿 `msg-<id>` 文本格式时不要假设固定长度。
- 复现要点（只读，勿复制 DB）：`.venv/Scripts/python.exe -c` 内用 `sqlite3.connect(pathlib.Path(db).resolve().as_uri()+"?mode=ro", uri=True)`；关键 SQL：`select count(*),max(created_at),max(rowid),max(local_id) from messages`、`select match_confidence,match_method,count(*) from recall_events group by 1,2`、`select key,value,updated_at from collector_meta`、`pragma integrity_check`。
- 撤回：`is_valid=0` 共 403 行且 `invalid_reason` 全为 `recalled`，`max(recalled_at)=1788449809`（2026-09-03 23:36:49）；`recall_match_method`：`in_place_rewrite` 352、`unique_actor_latest` 51（另有 39 条 `recall_events` 为 `unmatched`，不使任何消息失效）。
- **最新撤回事件**：`select room_username, event_key, occurred_at, collected_at, matched_message_key, match_method, match_confidence from recall_events order by occurred_at desc limit 1` → `49288330907@chatroom`，`event_key=3551542287915012444`，`occurred_at=1788449809`（2026-09-03 23:36:49），`collected_at=1788449837`（23:37:17），匹配到自身 `message_key`，`in_place_rewrite` / `exact`，演员名长度 7 字符（不在此抄录昵称）。另：`recall_events` 最晚一次写入是 `collected_at=1788462388`（2026-09-04 03:06:28，针对更早事件的重扫 upsert），比消息流停止晚约 3.3 h。
- 字段质量：`sender_room_nickname_is_explicit` 1→31177、0→1122；`sender_username`/`sender_room_nickname` 空值 0；`local_type` 直方图：1→27127、47→1813、244813135921→1292、3→887、**10000→859**（System，撤回解析入口），其余为 0x??00000031 形态的复合类型。
- `collector_meta`：`backfill_completed_at=1788450353`(09-03 23:45:53)、`collector_database_ready='0'`(09-11 14:24:28)、`collector_heartbeat_at=1789145781`(**09-12 00:56:21**)、`collector_started_at=1789107868`(09-11 14:24:28)、`sender_reconcile_last_result={"scanned":1591,"repaired":1591,"unresolved":0,…}`(09-01 16:44:15)。
- 解释：`collector_database_ready=0` 表示本副本最近一次启动时看不到微信库 → 无新消息，但采集线程仍每 5 s 写心跳，因此文件 mtime 新而数据停在 09-03。
- 迁移缺口：`pragma table_info(messages)` 无 `is_self_sent`（对比 `store.py:221`）；`group_members` 已有 `missing_since_at/missing_sync_count/left_at`。`member_events` 只存在于两个大群（小群成员全在首快照基线内）。

## 7. 测试覆盖图（全部通过 `PYTHONPATH=plugins/group-stats-plugin/src`）

| 关注点 | 具体测试（文件名∶行） |
|---|---|
| schema/元数据幂等 | `test_collector_store.py:38 test_meta_claim_is_at_most_once`、`:164 test_schema_migration_does_not_duplicate_native_member_events` |
| 成员进退/改名/名单抖动 | `test_collector_store.py:54 test_member_departure_requires_two_consecutive_missing_snapshots`、`:95 test_transient_member_list_gap_does_not_create_departure`、`:119 test_new_member_and_rejoin_are_recorded`、`:202 test_real_nickname_change_is_recorded` |
| 群昵称/兜底升级 | `test_collector_store.py:31 test_group_nickname_is_persisted`、`:302 test_member_sync_upgrades_a_fallback_name_to_explicit_room_nickname` |
| 发送者修复/自发标记 | `test_collector_store.py:216 test_stale_blank_replay_cannot_erase_resolved_sender`、`:262 test_self_sent_marker_is_persisted_and_updated`、`:275 test_incomplete_sender_rows_are_available_for_reconciliation` |
| 撤回 | `test_collector_store.py:346 test_recall_invalidates_latest_message_by_unique_actor`、`:366 test_exact_server_id_has_exact_confidence`、`:381 test_in_place_recall_preserves_original_text_and_invalidates_exact_message`、`:491 test_unmatched_recall_event_can_be_upgraded_by_in_place_reconciliation`、`:518/:527/:530 RevokeParserTest.parse_recall / non_recall_is_ignored / parse_factory_json_recall`、`test_recall_sync.py:51/:83` |
| 回填水位 | `test_backfill.py:19/:27/:35/:42`（空/负/正 limit、`created_after` 停在水位） |
| 报分实时预检 | `test_plugin_member_refresh.py:141/:154/:172/:183/:199/:215/:240/:261`（按群时钟、同秒不算新鲜、缓存名单不得放行等）、`test_member_refresh.py:50`（新人报分即时可算） |
| 发布门禁 | `test_collector_health.py:32/:34/:38/:52/:61/:66`（静默群健康、镜像落后阻断、自发消息不阻塞、心跳过期、群不匹配 fail-closed、等待追平） |
| Hook 宿主 | `test_native_receiver.py:73/:80/:92/:113`（profile/进程选择/build-id）、`:127/:137/:148/:161/:188/:193/:213/:231/:238`（去重、有界队列、归一化、回调容错、Frida 可选、失败必 detach、socket 安全） |
| Hook 消费端 | `test_native_events.py:40-58`（字段校验）、`:64/:67`（去重键）、`:118/:128/:142/:153/:161`（限流/过滤/坏行/断线/CLI） |
| 参考 Hook 安全 | `test_rt_hook_safety.py:13/:18/:24/:30/:35`（`syncSink` 必须关、hook 冲突 fail-closed、单实例 flock、systemd 前台、MANIFEST 哈希） |

**覆盖缺口**：没有真实 Frida 进程内测试（全部用 stub/假对象）；`hooks/receiver/profiles/*.json` 未被测试断言“偏移已填齐”，因此 §4.3 的空内容不会被 CI 拦住；`plugin.py:193-229` 的线程循环、`_backfill` 的真实数据库翻页、`recall_reconcile_requests` 端到端（宿主写+插件完成）都只有单元级替身，无集成测试；`data/wechat-ai/config.yaml` 与 `群组简称表.csv` 的群列表一致性无测试。

## 8. 风险

- **DB 写竞争**：唯一写入者是插件线程（`plugin.py:193-229`），WAL + `synchronous=normal` + `timeout=30`（`store.py:83-86`）；分析端一律 `mode=ro`（`collector_health.py:32`、`verify_native_receiver.py:53`，接手说明 §6）。**例外**：`recall_sync.py:36` 以读写连接打开并 `insert into recall_reconcile_requests`（`:71-78`），发布/统计期间会对采集库产生真实写入——不是纯只读。
- **WAL/只读规则**：本机 `-wal` 0 字节、`-shm` 32 KB，`mode=ro` 可正常读；不要复制正在写入的 DB，迁移用 SQLite 在线备份（接手说明 §6、`README-Linux.md:171`）。
- **插件改动生效路径不同**：Linux `-e` 安装→重启 `wechat-points-bot.service` 即可（`setup.sh:98`、`README-Linux.md:158`）；Docker 必须 rebuild（`docker/wechat-ai.Dockerfile:6-7`）；若改插件 `pyproject.toml` 的入口点/依赖则需重跑 `setup.sh`。本副本 `.venv` 未安装插件包，测试必须带 `PYTHONPATH`。
- **Windows/Linux 分歧**：本副本无 `native-config.yaml`，`config.yaml` 是 Docker 时代 5 群配置（库中仅 4 群）；插件依赖 `bot.database_service` 的 Linux 专用可选钩子 `refresh_contact_snapshot`，非 Linux 实现会静默跳过（`plugin.py:454-468`）；hook 侧 `native_events`/`native_receiver` 依赖 `AF_UNIX`，Windows 上不可用（`native_events.py:73-74`、`native_receiver.py:586-587`）。
- **未确认**：服务器 rt-hook 单元的 `ExecStart`/是否设 `WECHAT_RT_HOOK_SOCKET`；生产库实际行数与 mtime；`wechat-points-rt-hook.service` 跑的是 `lib/wechat-rt-hook` 还是 `hooks/receiver`；`from/to/content` 偏移是否已在服务器 profile 中补齐。
