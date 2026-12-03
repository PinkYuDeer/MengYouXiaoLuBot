# 微信群消息统计

本仓库是我们的业务项目；上游 [ChisBread/wechat-ai](https://github.com/ChisBread/wechat-ai) 固定在 `lib/wechat-ai` submodule 中。根项目只负责本地编排、验收客户端，以及后续的群消息采集与统计逻辑，不直接修改上游代码。

## 开源协议

本项目自有代码采用 [GNU Lesser General Public License v3.0（LGPL-3.0-only）](LICENSE)。LGPL v3.0 的补充条款应与 [GNU GPL v3.0 全文](COPYING) 一并阅读。

`lib/` 中的上游项目及其他第三方组件保留各自的许可证。

## 当前里程碑：第一次收、发消息

前置条件：Docker Desktop 使用 Linux containers，微信扫码登录由本人完成。

```powershell
git submodule update --init --recursive
docker compose up -d
```

打开 `https://localhost:3101`，忽略本地自签名证书警告并扫码登录。管理台位于 `http://localhost:8100/dashboard`，账号与密码保存在未纳入 Git 的 `.env`。

登录后运行：

```powershell
# 1. 确认数据库、窗口与 RPA 状态
uv run wechat-acceptance status

# 2. 搜索目标群
uv run wechat-acceptance chats --limit 20
uv run wechat-acceptance contacts "群名"

# 3. 收取最近 5 条消息
uv run wechat-acceptance receive "群名" --limit 5

# 4. 先 dry run，不会发送
uv run wechat-acceptance send "文件传输助手" "wechat-ai 首次收发测试"

# 5. 人工确认目标和正文后真实发送
uv run wechat-acceptance send "文件传输助手" "wechat-ai 首次收发测试" --execute
```

`data/` 保存微信账号数据库、运行日志和自动发现的密钥，已被 Git 忽略。Compose 端口只绑定 `127.0.0.1`；MCP 写入开关当前为首次发信验收而开启，完成验收后可在 `.env` 中关闭。

当前 Compose 固定使用上游发布镜像的 digest，避免安装时间变化导致 Python 间接依赖漂移；对应源码仍由 `lib/wechat-ai` submodule 固定和审查。

## 实时群统计采集

派生镜像安装了 `group-stats-collector` 插件。它直接接入容器内数据库消息流水线，不依赖浏览器页面保持打开：

- 目标群使用稳定 ID `49288330907@chatroom`，群名变化不影响采集。
- 每 5 分钟直接重读微信当前 `contact.db` 中的群 protobuf（不复用启动缓存），同步成员加入、退出和群昵称修改，并分别保存群昵称和全局昵称。
- 消息额外保存 `sender_room_nickname_is_explicit`；群昵称为空时允许回退显示，但不会伪装成显式群昵称。
- 启动时按时间顺序回填最近 500 条，之后跟随上游约 0.75 秒的数据库轮询实时采集。
- 撤回系统消息会写入 `recall_events`；匹配到的原消息设置 `is_valid=0`、`invalid_reason=recalled`。
- 统计查询只计算 `is_valid=1` 的文本消息。

查看采集状态：

```powershell
uv run wechat-stats status
```

按群昵称统计有效消息数：

```powershell
uv run wechat-stats summary 49288330907@chatroom --limit 50
```

查看群成员昵称快照或撤回匹配情况：

```powershell
uv run wechat-stats members 49288330907@chatroom --limit 20
uv run wechat-stats recalls 49288330907@chatroom --limit 20
```

统计数据库位于 `data/wechat-ai/group_stats/group_stats.db`，使用 WAL 模式，允许容器持续写入时由宿主机只读查询。撤回事件包含原消息 ID 时会精确匹配；缺少 ID 时，如果撤回者群昵称能唯一映射到成员，则匹配时间窗口内该成员最近一条有效消息并标记为 `heuristic`；无法唯一识别时保留为 `unmatched`。

## 积分分析与 Excel

积分分析直接读取实时统计库，因此撤回状态和新消息会在下一次刷新时生效。只有完整包含 `@隐蔽之裤#566925` 的终稿才是积分候选：

- 周日叠加模板把 1–8 分换算成 8–1 名；同一行两人的原始分相加，作为两人的本局积分。
- 普通八排模板按第一至第八名直接获得 8–1 分，不做双人叠加。
- 相同参与者集合在十分钟内重复提交时，只保留最后一条。
- 群昵称 `#` 前 ID 精确匹配才会直接计分；人工确认过的旧名登记在 `config/积分别名表.csv`。
- 非精确匹配进入待确认，不会提前计分。建议会综合当前成员表、接龙末位与发送者、队长模板发送者、逐步填分发送者、车号、时间和名单重合度；同时进行的车按这些上下文拆分。

查询一天或自定义时间段：

```powershell
uv run wechat-stats points 49288330907@chatroom --date 2026-08-30

uv run wechat-stats points 49288330907@chatroom `
  --start "2026-08-30 20:00:00" `
  --end "2026-08-30 23:00:00"
```

导出多 Sheet Excel：

```powershell
# 不传日期时统计数据库中的全部历史消息，并导出到 outputs/points/。
.\scripts\export_points_excel.ps1

.\scripts\export_points_excel.ps1 -Date 2026-08-30

# 接受可归属到成员且可信度达到中/高等级（>=75%）的上下文或模糊匹配。
.\scripts\export_points_excel.ps1 -Trust

# 每 30 秒按实时数据库重新生成；按 Ctrl+C 停止。
.\scripts\export_points_excel.ps1 -WatchSeconds 30
```

单次命令执行一次全量统计；执行期间会显示消息读取、上下文匹配、车次构建以及 7 个 Sheet 的进度。带 `-WatchSeconds 30` 时会每 30 秒重新读取全部历史数据库并覆盖刷新 Excel。Docker 负责持续采集群消息；只有需要持续更新 Excel 时，才需要让这个 PowerShell 命令保持运行。需要局部测试时仍可使用 `-Date` 或成对的 `-Start/-End`。

确认“待确认”项目时，复制表格最后一列生成的命令，或手动执行：

```powershell
uv run wechat-stats confirm 49288330907@chatroom "春秋" "抖音搜炉石春秋#5442"
```

确认关系会写入 `config/积分别名表.csv`。该表固定三列为“模板中ID、群昵称ID、战网ID”：模板ID和群昵称ID都可以留空一个，但战网ID必须填写。当“模板中ID → 战网ID”能唯一定位成员时，程序会自动把该成员 `#` 前的群昵称ID补入同一行；群昵称ID也可以把小号或旧昵称归并到指定战网ID。积分、名次和人数均按战网ID汇总，展示优先采用战网ID，没有战网ID时才回退到群昵称。只有映射确实属于同一个玩家时才应确认；红色未匹配项需要先人工找到准确成员。直接使用 CLI 时，Trust 参数为 `uv run wechat-stats points 49288330907@chatroom --trust`。

Excel 通常包含“概览、全部消息、车次表、名次表、积分表、待确认、使用到的别名记录”；Trust 模式额外包含“自动确认”。概览中的人数和总积分只统计已经按当前匹配模式接受的车次；车次 ID 统一为 `车NN_MM-DD_HH-mm`，时间优先取接龙首次登记满 8 人的时刻，若没有满员接龙则取该车第一条登分消息的时刻，`NN` 按该时间顺序连续编号。车次表一车一行，依次登记车次 ID、日期、时间、积分状态、队长 ID、接龙时长、最终登记消息，并将该车全部接龙消息和全部登分过程消息按时间顺序展开为动态列。每个消息单元格按“消息 ID、发送人、消息内容”换行展示。待确认附带车次号，并按绿色/黄色/橙色/红色表示高/中/低/未匹配；未匹配表示没有唯一建议成员，可信度固定显示为 0%。待确认和自动确认都会保留最终采用规则、全部命中规则以及每条规则的置信度和证据；自动确认只列出 Trust 已计分但尚未精确或人工确认的匹配。“使用到的别名记录”只展示本次有效计分实际使用的别名，完整持久化配置仍为 `config/积分别名表.csv`。消息 ID 以 `msg-` 文本前缀保存，避免 Excel 把 19 位 ID 转成科学计数法并损失精度。
