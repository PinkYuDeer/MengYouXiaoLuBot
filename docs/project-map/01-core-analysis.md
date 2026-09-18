# 01 · 核心计分与分析链路地图（离线分析切片）

> 观察基线：2026-09-12 01:28 +08:00，分支 `linux`，Windows 测试副本。
> 本文件只读映射；所有 `file:line` 对应当次读取内容。测试**未在本机重跑**（原因见 §6）。
> `config/群组简称表.csv` 正被并发写入（mtime 2026-09-12 01:25:58，sha256 `D9FD0CEB…9E6E4`），其内容为移动目标。
> 生产 `/opt/wechat-points` 是否与本副本一致 **未确认**（接手说明 L13：服务器目录无 `.git`）。

## 1. 模块清单（本切片）

| 文件 | 规模 | 作用 |
|---|---|---|
| `src/wechat_group_stats/points.py` | 3082 行 / 125,813 B | 全部计分内核：候选判定、模板解析、身份解析、接龙/车次、去重、矩阵与 CSV 导出 |
| `src/wechat_group_stats/stats_cli.py` | 432 行 / 18,525 B | `wechat-stats` 入口：`status/members/summary/recalls/confirm/points` |
| `src/wechat_group_stats/workbook_cli.py` | 1078 行 / 45,047 B | `wechat-points-workbook`：校验分析 JSON 契约并生成 xlsx（单群/跨群） |
| `src/wechat_group_stats/rooms.py` | 210 行 / 8,381 B | `群组简称表.csv` 读写、简称→群 ID 解析、显示名回刷 |
| `src/wechat_group_stats/recall_sync.py`（相邻） | 111 行 / 4,488 B | 请求采集端对指定时段做撤回复核（**会写采集库**，见 §7.4） |
| `src/wechat_group_stats/online_config.py`（相邻） | 77 行 / 3,400 B | `在线积分表.json` 的无依赖只读读取（`realtime_messages.*`、`scheduled_extra_rooms`） |
| `config/积分别名表.csv` | 18 行 | 持久别名表，固定三列 |
| `config/群组简称表.csv` | 6 行（5 群：0/1/2/4/6） | 计分群白名单 + 稳定房间 ID |
| `config/赛季时间表.csv` | 4 行（S1/S2/S3） | 赛季区间、自动统计起点、历史工作表、封档 |
| `config/奖惩表.csv` | 2 行 | 按战网 ID + 赛季的局数增减 |
| `config/在线积分表.json` | 54 行 | 金山文档目标、文案池、定时公告、公告专用群 |
| `tests/`（本切片 8 个文件） | 146 个测试方法 | 见 §6 |

## 2. 入口点与调用链

`pyproject.toml` L25-35 定义 console scripts；与本切片相关的是：
`wechat-stats = wechat_group_stats.stats_cli:main`（L27）、`wechat-points-workbook = wechat_group_stats.workbook_cli:main`（L29）。
其余 `wechat-acceptance`(L26) / `wechat-native-events`(L28) / `wechat-points-publish`(L30) / `wechat-captains-publish`(L31) / `wechat-activity-export`(L32) / `wechat-member-changes`(L33) / `wechat-points-realtime`(L34) / `wechat-native-receiver`(L35) 属于实时/发布切片，不在本文件展开。

- `wechat-stats` 子命令在 `stats_cli.py` L187-241 注册：`status`(L188)、`members`(L190-192)、`summary`(L194-197，`--since` 为 Unix 秒)、`recalls`(L199-201)、`confirm`(L203-210)、`points`(L212-241)。
- `points` 关键参数：`--date/--start/--end`(L217-219)、`--timezone`(L220)、`--aliases`(L221)、`--trust`(L222-226)、`--progress`(L227-231)、`--duplicate-window`（默认 **600**，L232）、`--output-dir`(L233)、`--json-output`(L234)、`--watch`(L235-241)。
- 数据源默认值：`DEFAULT_DB = data/wechat-ai/group_stats/group_stats.db`（L26）、`config/积分别名表.csv`（L27）、`config/群组简称表.csv`（L28）。分析连接 `sqlite3.connect("file:...?mode=ro", uri=True)`（L39）。
- Excel 导出链：`scripts/export_points_excel.ps1` 逐群跑 `uv run wechat-stats points <room> --json-output <tmp> --progress`（L117-121，可选 `--trust` L128-130），再 `uv run wechat-points-workbook room|combined`（L154、L204-219）。参数：`-Room/-Date/-Start/-End/-Output/-OutputDirectory(默认 outputs\points，L8)/-Trust/-WatchSeconds`。
- `workbook_cli.py` 另有独立子命令：`room <analysis.json> <out.xlsx>`、`combined <out.xlsx> <analyses...>`（L1029-1038）。

## 3. 数据模型

### 3.1 候选消息闸门
- `MENTION_RE`（`points.py` L23-25）接受 `@隐蔽之裤#566925` **或** `@萌友小鹿机器人`（后跟空白/结尾/标点边界）。
- `recognized_score_participant_count`（L986-1044）不解析身份，只数结构化行；`is_scoring_candidate_text` 要求 ≥4（L1047-1053）。
- 排除：`INTERNAL_REVIEW_PREFIX`（`【萌友积分核查】`，L22）开头、`BOT_MENU_COMMAND_RE` 旧命令（L26-32、L1001-1006）；仅在 `local_type in (1,2) and is_valid=1` 内取数（L1993-2000、L2012-2013）。
- 提及切换管控：`MENTION_CUTOVER = 2026-09-04 00:00 Asia/Shanghai`（L35）；`mention_hold_reason`（L857-864）对 09-03 用新提及、09-04 零点后用旧提及的整车置 `scoring_hold_reason`；`data/报分消息确认表.csv` 命中后清空（L815-826、L2017-2018）；跨群转发不绕过 hold，命中的 hold 会合并（L1940-1945）。

### 3.2 模板解析（标题不决定规则，八行才是）
- `parse_score_message`（L926-971）：先试 `_parse_weekday`（L1167-1219），落空再试 `_parse_weekend`（L1056-1101），`template_type` 分别为 `weekday_ranking` / `weekend_overlay`（L939-945）；`_template_header`（L1266-1317）只负责队长与车号。
- 工作日：行首锚定 `^第\s*([一二三四五六七八1-8])\s*名\s*[:：]*\s*(.*?)\s*$`（L1173-1175），`points = 9 - rank`（L1200）。
- 单条空名次行（`第三名：`）按隐式 `X` 处理并留待接龙补全；≥2 条空行 → `ParseError("multiple_blank_rank_rows")`（L1188-1192、L1217-1218）。`x/×/✕/✖` 统一为 `unknown_placeholder`（L101-104）。
- 周末叠加：按行尾两个 `[1-8]` 数字切分两名玩家（L1104-1164）；`rank = 9 - 原始分`，`points = 两人原始分之和`（L1072-1078）；最优切分与次优差 <0.03 且签名不同 → `ambiguous_pair_split`（L1149-1163）。
- 结构校验（L949-959）：必须 8 条、身份不重复、名次恰为 1..8；失败原因 `participant_count_not_8` / `no_known_participants` / `duplicate_participant` / `ranks_not_1_to_8`，另有 `missing_required_mention`(L932)、`invalid_pair_lines`(L1097)、`scores_not_1_to_8`(L1100)、`cannot_split_pair`(L1146)。拒绝明细进 `result["rejected_messages"]`（L2434-2453、L2235）。

### 3.3 身份解析阶梯（`MemberIndex.resolve`，L424-530）
`normalize_identifier`（L96-98）= NFKC + casefold + 去空白 + 去 `丶` + 仅保留 `0-9a-z\u4e00-\u9fff`；输入先剥 `（击杀/淘汰/被击杀）` 注解（L41-44、L428）。

| 顺序 | method | confidence | `is_confirmed`？ | 代码 |
|---|---|---|---|---|
| 0 | `confirmed_alias` | 1.0 | ✅ | L444-462（别名行；无成员时造 `alias:<battleid>` 计分身份 L456-460） |
| 1 | `room_id_exact`（`#` 前） | 1.0 | ✅ | L619-620 |
| 2 | `room_nickname_exact` | 0.99 | ✅ | L621-622 |
| 3 | `contact_name_exact` | 0.96 | ❌ | L623-624 |
| 4 | `unique_contains`（len≥2） | 0.90 | ❌ | L628-629 |
| 5 | `unique_reverse_contains`（len≥3） | 0.86 | ❌ | L630-633 |
| 6 | `unique_subsequence`（len≥4） | 0.84 | ❌ | L635-636 |
| 7 | `fuzzy` | `ratio*0.90`，阈值 0.78(len≤5)/0.55 | ❌ | L638-642 |
| — | `cross_room_*`（他群成员兜底） | 同上述分 | ✅（仅 exact 两种） | L491-504 |
| — | `ambiguous` / `not_found` / `empty` / `unknown_placeholder` / `invalid_configured_alias` | 0.0 | ❌ | L431-435、L463-469、L506-529 |

- 本群精确身份压过所有跨群候选（L480-504）；并列分差 <0.03 时若 `score_identity_key` 相同则取最优，否则 `ambiguous`（L515-529）。
- 计分身份：`battle:<归一化战网ID>`，无战网 ID 退化为 `wechat:<wxid>`（L187-189）。`is_confirmed`（L666-678）额外要求 `member.battle_id` 非空，method ∈ {`room_id_exact`,`room_nickname_exact`,`cross_room_id_exact`,`cross_room_nickname_exact`,`confirmed_alias`,`context_relay_difference`}。
- 自证战网 ID：独立消息恰为 `name#digits` 且与本人昵称一致、同一账号无冲突 → 绑定（L322-386）。
- 上下文增益（`enhance_records_with_context` L1744-1838）：`context_captain_sender` 0.97（L1626-1631）、`context_score_fill_sender` 0.78/0.90/0.97（L1643-1651）、`context_name_introducer` 0.82（L1659-1666）、`context_relay_roster` 0.74/0.86/0.95（L1682-1690）；两组票差 <0.15 → `context_conflict` 置空成员（L1792-1807）。`context_relay_difference` = 完整 8 人接龙减已确认 7 人，唯一剩余者 1.0（L1694-1741）。
- 解析结果按归一化 ID 缓存（L303-306、L436-438）；上下文窗口一律取起点前 **7200 秒**（L1984、L1434-1436）。

### 3.4 严格 / Trust 接受面
`accepted(entry)`（L2076-2082）= `is_confirmed` **或**（`trust_context` 且 `member.battle_id` 非空且 `match_confidence ≥ 0.75`）。据此把车分为 `pending`（L2089-2093，含 hold 车）与 `kept`（L2094-2098）；`pending_matches` 可信等级：`未匹配`/低(<0.75)/中(≥0.75)/高(≥0.90)（L2473-2480）；Trust 自动确认表另出（L2545-2592）。

### 3.5 车次构建与编号
- `car_timestamp` = 该车接龙首次满 8 人的时间（`_relay_completion_timestamp` L1602-1604），否则首条登分修订时间，否则终稿时间（L2105-2113）。
- 列名 `车{index:02d}_{MM-DD_HH-mm}`（L2117-2120），序号按 `(car_timestamp, created_at, message_key)` 排序、**包含 pending 车**，故 `car_count = len(structurally_valid)`（L2186）。
- 接龙链条：同 label 分链（间隔 >600s、2 行小名单在 ≥5 后、满 8 后再次满 8 均开新链，L1479-1506）；一条链只归一辆车（L1547-1579）；匹配分 = 重叠(≥3) + 队长相似 + 完整度 − 有界时间惩罚（`RELAY_TIME_SCALE_SECONDS=1800`、`RELAY_TIME_MAXIMUM_TIME_PENALTY=2.0`，L60-61、L1514-1544）。
- 队长：模板显式 `队长` 值优先，否则接龙第 1 人，否则留空待确认（L1320-1333）；再解析为战网 ID（L2629-2659）；`data/队长确认表.csv` 可按消息 ID 强制覆盖（L829-854、L2695-2700）。

### 3.6 去重（三趟，均保留最新）
1. `_deduplicate_same_input_ids`（L2362-2396）：上下文增强**之前**，原始 ID 集合 + 模板类型相同且间隔 ≤ 窗口 → `ten_minute_same_input_ids`；含 `X` 的记录不参与。
2. `_deduplicate_cross_room_records`（L1866-1947）：跨群精确同结果（`_cross_room_result_matches` L1841-1863，逐个名次比 rank/points/身份，叠加车还比 pair 结构），全库 ±窗口范围（L1884-1897），保留更新的一条 → `cross_room_exact_result`（L1935-1938）。
3. `deduplicate_records`（L2244-2359）：(a) `participant_signature` 相同且在窗口内 → `ten_minute_same_participants`（L2265-2267）；(b) `exact_result_signature` 聚集在 `EXACT_RESULT_DUPLICATE_WINDOW_SECONDS=1800` 内 → `exact_result_nearby` / `exact_result_standalone`（L66、L2286-2308）；(c) 孤立重发与有上下文车合并 → `exact_result_standalone`（L2310-2356）。
   被顶掉的记录保留 `superseded_message_keys` 与原因（L2254-2262），进入 `deduplicated_messages`，`全部消息.csv` 里给出中文状态（L2794-2802）。

### 3.7 撤回失效
- 采集端把撤回原消息置 `is_valid=0, invalid_reason='recalled'`；分析对无效行产出 `message_invalid:<reason>`（L2012-2013），跨群查询也只取 `is_valid=1`（L1889）。
- `wechat-stats points --date/--start/--end` 会调用 `request_recall_reconcile`（`stats_cli.py` L340-352），它在采集库里 **insert** `recall_reconcile_requests`（`recall_sync.py` L36、L71-78），并有 20s 心跳门槛（L43-47）、120s 结果复用（L53-69）、默认 30s 超时（L24、L79-96）。

### 3.8 别名表回写
- 读：`load_aliases`（L763-812）支持 CSV（`模板中ID/模板ID` + `群昵称ID/群昵称Id/群昵称id` + `战网ID`；旧式 `昵称,战网ID` 两列 L770-777；`read_csv_text` 兼容 utf-16/utf-8-sig/gb18030，L748-760）与 TOML 兜底（L802-812）。
- 写：`write_aliases`（L867-904）固定输出 `模板中ID,群昵称ID,战网ID`、utf-8-sig、按归一化 ID 排序、原子替换；`save_alias`（L907-923）按模板 ID 去重后追加。
- 运行时回写者：`stats_cli points`（L353-361，仅在 `MemberIndex` 增强后的表与原表不同时写）、`stats_cli confirm`（L295-313）、`online_points`（L755-757）。`MemberIndex.__init__` 会用当前成员库刷新过期的 `群昵称ID`（L255-293）。

## 4. 配置契约（列名逐字）

| 文件 | 精确列/键 | 控制什么 | 运行时写入者 |
|---|---|---|---|
| `config/积分别名表.csv` | `模板中ID,群昵称ID,战网ID`；`战网ID` 必填，另两列至少一列非空（L787-800） | 模板 ID / 完整群昵称 → 稳定战网 ID | `stats_cli.py` L360、L303；`online_points.py` L756 |
| `config/群组简称表.csv` | `群名,简称,房间ID`（`rooms.py` L22）；读取端兼容 `群名称`/`群简称`/`群ID`/`roomid`/`RoomID`/`room_id`（L23-25） | 计分群白名单、简称→房间 ID | `rooms.sync_room_table` 自动注册/回刷（L99-149，经 `stats_cli.py` L267-273、L282-287） |
| `config/赛季时间表.csv` | `赛季,开始日期,结束日期,自动统计开始日期,历史积分工作表,封档`；必需子集不含 `封档`（`online_points.py` L203）；`历史积分工作表` 用 `\|` 分隔多表（L219-223）；`封档` 真值集合 `是/true/yes/1/已封档`（L224-225） | 赛季区间与重叠校验（L230-232） | 无（人工维护） |
| `config/奖惩表.csv` | `ID,赛季,局数`；`ID` 必须 `名称#数字`（L287）；`局数` 允许 `+/-` 整数（L292）；同键多行累加（L297） | 赛季排行榜局数增减，不动场均分 | 无（人工维护） |
| `config/在线积分表.json` | 必填 `url`+`output`（L2291-2301）；`captain_url`/`captain_output`（L2304-2316）；`realtime_url`（缺省回退 `url`）/`realtime_name`/`realtime_output`（`realtime.py` L1260-1276）；`realtime_messages.{feedback_destination,scheduled_destination,scheduled_extra_rooms,received_pool,completed_pool,recall_pool,scheduled[]}`（`realtime.py` L637-647、L691-693、L3226） | 金山目标、文案池、公告时段与公告专用群 | `realtime.py` 会回写 `realtime_url/realtime_name`（L1271-1279），并用 `update_pinned_content` 覆盖 `scheduled` 中 `pinned_links` 的 `content`（L1282-1302） |
| `config/在线积分表.json` → `realtime_messages.scheduled_extra_rooms[]` | 每项**只允许** `room_username`+`display_name`（`online_config.py` L27-31），群 ID 必须 `...@chatroom`（L34） | 公告专用群，禁止被自动提升为计分群 | 无（人工维护） |
| `data/报分消息确认表.csv`（非 config） | `群ID,消息ID,确认`；确认真值 `是/通过/确认/true/1`（L820-826） | 解除提及切换 hold | 无（人工维护） |
| `data/队长确认表.csv`（非 config） | `消息ID,队长战网ID`（L840-841），消息 ID 全局唯一无需群列 | 强制指定某条登记消息的队长 | 无（人工维护） |

当前实测：`群组简称表.csv` 有 0/1/2/4/6 共 5 群；`在线积分表.json` 的 `scheduled_extra_rooms` 为 3群 `43761658135@chatroom`（公告专用，`rooms.sync_room_table` 以 `excluded_room_usernames` 排除，L104-112、L125）。

## 5. 产物与文件名

- `wechat-stats points --output-dir DIR` → `export_csv_tables`（L2878-3016）：`全部消息.csv`、`车次表.csv`（列含 `车次ID/日期/时间/积分状态/队长ID/队长战网ID/接龙时长秒/最终登记消息/接龙消息NN/登分消息NN`，L2888-2899）、`名次表.csv`、`积分表.csv`、`待确认.csv`、`使用到的别名记录.csv`，以及**仅 Trust 模式**的 `自动确认.csv`（L2973-3002）。
- `--json-output FILE` → 分析 JSON，`analysis_schema_version: 2`（L21、L2174）；顶层键见 L2173-2239（如 `car_table/pending_matches/auto_confirmed_matches/deduplicated_messages/rejected_messages/all_messages/rank_table/points_table/used_aliases`）；`stats_cli` 追加 `room_short_name/room_label/room_display_name/room_table`（L382-393）与 `written_files`（L395-397）。
- `--watch SECONDS` → 每轮打印精简 JSON（`generated_at/valid_message_count/rejected_message_count/written_files`，L411-419），并每轮重写 CSV/JSON 与分析（L327-404）。
- `wechat-points-workbook room` → 工作表严格模式 7 张：`概览,全部消息,车次表,名次表,积分表,待确认,使用到的别名记录`；Trust 多 `自动确认`（`workbook_cli.py` L632-636、L1009、L1054-1058）。
- `wechat-points-workbook combined` → `名次汇总` / `积分汇总`，列名带群简称前缀、同一战网 ID 跨群合并（L866-968、L1065）。
- `scripts/export_points_excel.ps1` → `outputs/points/points-<roomLabel>-<periodLabel>.xlsx` 与 `points-all-rooms-<periodLabel>.xlsx`（L200、L214；`periodLabel ∈ {日期, custom-range, all-history}` L34）。**实测 `outputs/points/` 当前为空**；`outputs/online/` 保留最近实际产物：`炉石萌友小酒馆积分表-发布源.xlsx`、`…积分表-发布源.state.json`、`炉石萌友小酒馆队长开车统计-发布源.xlsx`、`炉石萌友小酒馆积分表（内测实时）-发布源.xlsx`、`points-{0,1,2,4,6}-2026-09-03.xlsx`、`points-all-rooms-2026-09-03.xlsx`、`history/2026-08-31..2026-09-03.zip`、`微信群成员变动-服务器样例.xlsx` 等。
- Excel 硬约束：`MAX_EXCEL_ROWS=1_048_576`、`MAX_CELL_TEXT=32_767`，超长文本截断为 `…[截断]`（`workbook_cli.py` L55-56、L384-388）；消息 ID 一律写成 `msg-<id>` 文本（L409-410）；以 `=` 开头的用户文本强制为字符串（L391-397）。

## 6. 测试覆盖地图

计数（AST 静态统计，非运行结果）：本切片 8 个文件共 **146** 个测试方法 —— `test_points.py` 75（`PointTemplateTest` L69 35 个 + `PointAnalysisTest` L598 40 个）、`test_bot_queries.py` 33、`test_notice_attachments.py` 14、`test_rooms.py` 9、`test_workbook.py` 6、`test_member_query.py` 3、`test_publish_logging.py` 3、`test_delivery.py` 3。整个 `tests/` 28 个文件共 **388** 个测试方法 = 任务书/接手说明的 `377 passed + 11 skipped`（接手说明 L144 写 376，疑为过期 1 个）。

| 被锁定的行为 | 测试 |
|---|---|
| 周末叠加：1–8 分映射 8–1 名且同行两分相加 | `test_points.py::PointTemplateTest::test_weekend_overlay_builds_rank_and_pair_points`（L79） |
| 工作日名次直接得分 | `PointTemplateTest::test_weekday_ranking_is_direct_points` |
| 任意标题 + 八名次行仍按工作日模板 | `PointTemplateTest::test_arbitrary_header_with_rank_rows_is_weekday_ranking` |
| `四群第一车！ 队长 …` 群车号表头 | `PointTemplateTest::test_group_car_header_is_weekday_ranking` |
| 名次行缺/重复冒号容忍 | `PointTemplateTest::test_rank_rows_allow_missing_and_repeated_colons` |
| 仅群昵称精确、无战网 ID 不计分 | `PointTemplateTest::test_exact_room_name_without_battletag_is_not_score_confirmed` |
| 同战网 ID 多微信账号=同一身份 | `PointTemplateTest::test_duplicate_wechat_accounts_with_same_battletag_are_one_identity` |
| `（击杀）` 注解不阻塞精确匹配 | `PointTemplateTest::test_game_annotation_after_player_id_does_not_block_exact_match` |
| 别名表 CSV 两列旧格式 / GBK+模板ID 表头 | `PointTemplateTest::test_csv_alias_table_uses_nickname_and_battle_id_columns`、`::test_csv_alias_table_accepts_excel_gbk_and_template_id_header` |
| 别名战网 ID 带尾注仍绑定唯一成员 | `::test_alias_battletag_matches_unique_room_nickname_with_trailing_note` |
| 已确认战网 ID 无需在群成员库中 | `::test_confirmed_battletag_does_not_require_group_membership` |
| 模糊并列 → 0 置信度且不采用 | `::test_ambiguous_match_has_zero_confidence_without_unique_member`（L572） |
| 单条空名次行 = X 占位 | `PointAnalysisTest::test_single_blank_rank_row_is_an_x_placeholder` |
| 多条空名次行整条拒绝 | `::test_multiple_blank_rank_rows_are_rejected`（L1522） |
| 接龙 8−7=1 补全（含重复行版本） | `::test_single_x_is_inferred_from_complete_relay_roster`、`::test_single_x_is_inferred_when_complete_relay_has_duplicate_line` |
| 两个待确认 ID 时不得推断 | `::test_relay_difference_does_not_infer_when_two_ids_are_pending`（L1079） |
| 跨群完全相同结果只计一次且保留审计 | `::test_cross_room_identical_result_counts_once_and_retains_audit` |
| 跨群同名不同战网 ID 不合并 | `::test_cross_room_homonyms_with_conflicting_battletags_stay_separate` |
| 跨群转发不绕过提及 hold | `::test_cross_room_forward_does_not_bypass_mention_hold`（L713） |
| 跨越零点的单日决策与整段一致 | `::test_cross_room_midnight_boundary_decision_matches_combined_period` |
| 车次列取首个满 8 接龙时间且保留全部接龙消息 | `::test_car_id_uses_first_eight_player_relay_timestamp_and_keeps_all_relay_messages` |
| 连续车次各自保留接龙/登分过程 | `::test_consecutive_cars_keep_separate_relay_and_score_processes` |
| 严格/Trust 计分边界（自动确认） | `::test_fill_sender_context_improves_non_exact_match_and_all_messages_are_kept`、`::test_trust_accepts_context_name_introducer` |
| 撤回复核门禁（4 识别玩家） | `test_bot_queries.py::BotCommandParserTests::test_score_gate_requires_four_recognizable_players`（L130） |
| 旧机器人命令不被误判为不完整报分 | 同上（覆盖 `查询积分/查询车夫/夸我/发个车/出发咯/来一车/发车`，L138-145） |
| 昵称表解析与公告群不被提升 | `test_rooms.py::RoomTableTest::test_sync_does_not_promote_announcement_only_room_to_scoring`、`::test_numeric_shorthand_does_not_substring_match_ten` |
| 只读命令在 CSV 被占用时降级告警 | `RoomTableTest::test_read_only_room_resolution_can_warn_and_continue_when_csv_is_locked` |
| 工作簿契约版本/SHEET 顺序 | `test_workbook.py::WorkbookContractTest::test_contract_rejects_wrong_schema_version`、`::test_room_workbook_excludes_room_alias_sheet` |
| 跨群汇总列前缀与战网 ID 合并 | `::test_combined_matrices_prefix_rooms_and_merge_same_battletag` |
| Excel 占用时每秒重试直至释放 | `::test_locked_output_retries_once_per_second_until_excel_releases_it` |
| 管理群成员查询路由 | `test_member_query.py::MemberQueryTests::test_exact_management_room_command_accepts_wechat_spacing` |
| 发布默认输出不打印 JSON 但保留异常 | `test_publish_logging.py::PublishLoggingTest::test_default_cli_output_omits_json_but_keeps_captain_anomalies` |
| 交付包白名单/清单哈希/隐私文件排除 | `test_delivery.py::DeliveryTest::test_allowlist_excludes_private_runtime_and_embeds_portable_readme` |
| 异常附件幂等与预检 | `test_notice_attachments.py::NoticeAttachmentSendTests::test_text_and_file_send_once_after_both_preflights` |
| 无异常不发附件 | `::PublishAttachmentsTests::test_no_anomalies_no_attachment` |
| 生成物复用需校验未变 | `::ExportAuditTests::test_precomputed_detail_workbooks_reuse_verified_unchanged_outputs` |

性能注记：任务书给出「377 用例约 7s」；**本机未复核**，因为跑 pytest 会写 `.pytest_cache/` 与 `__pycache__/`，超出本任务「只写 1 个文件」的写作用域。代码侧的性能设计可查：解析结果缓存（`points.py` L303-306、L436-438）、上下文窗口一次性取数再内存切片（L1973-1985）、跨群查询按窗口有界（L1895-1896）、每群懒建 `MemberIndex`（L1898-1913）、`_deduplicate_cross_room_records` 不递归做上下文分析（L1875-1881）。

## 7. 风险 / 漂移 / 尖锐边界

1. **文档与代码漂移（提及规则）**：`AGENTS.md`/`CLAUDE.md` 称候选必须含 `@隐蔽之裤#566925`；代码同时接受 `@萌友小鹿机器人`（L23-25），并有 2026-09-03/09-04 切换 hold（L35、L857-864）。
2. **文档与代码漂移（`is_confirmed` 集合）**：文档只列 `room_id_exact`/`room_nickname_exact`/`confirmed_alias`；代码还含 `cross_room_id_exact`/`cross_room_nickname_exact`/`context_relay_difference`（L666-678）。
3. **`config/points_aliases.toml` 已被删除**（工作区 `git status` 显示 ` D config/points_aliases.toml`），但 `AGENTS.md` 仍称其为遗留 stub，`load_aliases` 仍保留 TOML 分支（L802-812）。
4. **分析命令并非完全只读**：`wechat-stats points` 在显式指定日期/区间时会向采集库写 `recall_reconcile_requests`（`stats_cli.py` L340-352 → `recall_sync.py` L71-78）；且 `status` 等只读命令也会触发 `群组简称表.csv` 回写（`stats_cli.py` L262-263、L282-287）。
5. **CSV 自动回写会重排/丢格式**：`write_aliases`/`write_room_table` 固定列序 + 排序 + utf-8-sig 原子替换（L867-889、`rooms.py` L74-96），人工注释、列宽、额外列都会消失。
6. **手工 `群昵称ID` 可能被静默刷新**：`MemberIndex` 解析到成员后会改写别名行的 `群昵称ID`（L255-293），随后 `stats_cli` 落盘（L359-361）。
7. **车次号不稳定**：`车NN` 按 `car_timestamp` 在每次分析时重排（L2114-2120），补录/撤回/跨群去重都可能导致同一辆车换号，外部引用不要以 `车NN` 为键。
8. **`局数` 与分数口径**：`_build_matrix`（L2828-2875）中积分车同一身份同列**累加**（周末叠加对），名次车同列 `setdefault` 取首个；`局数` = 出现过该身份的列数，含 pending 车中已确认的玩家（L2125-2134）。
9. **Excel 占用会无限等待**：`_replace_when_output_is_available` 每秒重试直到文件被关闭（L979-997），定时发布/CI 中可能长时间挂起。
10. **契约硬失败**：`analysis_schema_version != 2` 直接抛 `ContractError`（L177-183），旧版分析 JSON 无法生成工作簿。
11. **静默截断**：超过 `MAX_CELL_TEXT` 的消息正文被截断为 `…[截断]`（L384-388）；`MAX_EXCEL_ROWS` 1,048,576 行是 Excel 上限。
12. **跨群去重是全库决策**：即使只导出单群/单日，也会读 ±窗口内所有群的候选（L1884-1897），因此单群结果受他群同期消息影响；已用「对称比较 + 保留最新 + 审计字段」加以约束（L1921-1946）。
13. **上下文窗口 2 小时是硬边界**：修订链与接龙归属默认下界 `created_at - 7200`（L1434-1436、L1521），超过 2 小时的早期版本不会链接。
14. **时间语义**：`--date` 为 Asia/Shanghai 的 `[00:00, 次日00:00)`；省略区间=全史（起点 epoch），`period_scope="all"`，并把 `start` 显示为首条消息时间（L2168-2172、L3047-3071）；`--date` 与 `--start/--end` 互斥（L3055-3056）。
15. **测试环境要求**：插件包未安装在根 venv，跑全量测试需 `PYTHONPATH=plugins/group-stats-plugin/src`（接手说明 L140），`tests/test_member_query.py` 依赖 `wechat_group_stats_plugin.member_query`；`tests/test_delivery.py` 以 importlib 直接加载 `scripts/build_delivery.py`（L13-16）。
16. **群集合多源**：计分群在 `群组简称表.csv`（现 0/1/2/4/6），公告专用群在 `在线积分表.json.realtime_messages.scheduled_extra_rooms`（现 3群）；两者语义不同，`derive_short_name` 会从群名里的数字猜简称（`rooms.py` L41-44），新增群若名字含数字可能被自动注册（L133-140）。

## 8. 未确认 / unknown

- 未重跑测试与任何 CLI；`377 passed / ~7s` 来自任务书与接手说明，未独立复核。
- 生产 `/opt/wechat-points` 与副本的差异未核实（本任务禁止触碰生产）。
- `outputs/points/` 为空，无法确认 2026-09-03 那批 `outputs/online/points-*.xlsx` 用的是哪次代码/哪条命令。
- `在线积分表.json` 中 `realtime_*`、`received_pool` 等键由 `realtime.py` 消费（超出本切片），此处仅按 grep 确认键名与校验位置，未核对全部语义。
- `groups`/`group_members` 真实数据规模未知（`data/` 未读取）。
