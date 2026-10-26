# Linux 原生部署

> **生产端唯一位置：`/opt/wechat-points`。** Windows 本机仓库仅用于测试和偶尔同步验证；正式修复、服务操作及在线上传均在服务器工作副本完成。

使用 `linux` 分支。微信、采集器、积分发布由 systemd 管理，不需要 Docker。当前部署目标为 CentOS 8.4 / x86_64。

已部署的服务器目录为 `/opt/wechat-points`，运行账户为 `wechatpoints`。若以 root 登录，日常统计及授权命令先切换账户：

```bash
su - wechatpoints
cd /opt/wechat-points
```

管理系统服务时退出回 root，运行 `tools/linux/install_services.sh`、`start_collector.sh` 或 `stop_collector.sh`；不需要给运行账户开放免密 sudo。首次安装仍按下文使用具备 sudo 权限的非 root 账户。

## 安装与登录

项目放在独立目录，由非 root 账户运行；安装依赖、注册系统服务时需要 sudo。

```bash
bash tools/linux/setup.sh
bash tools/linux/run.sh start
bash tools/linux/run.sh login
```

按提示设置 VNC 密码，在自己的电脑建立 SSH 隧道，再打开 `http://localhost:6080/vnc.html`，用手机扫码登录微信。公网不需要开放 6080、5901 或 8100 端口。服务器登录同一微信账号可能使原电脑上的 Linux 微信退出。

```bash
bash tools/linux/run.sh close-login
bash tools/linux/kdocs_login.sh
bash tools/linux/run.sh check-recipient
```

扫码确认后，机器人会把微信主窗口固定到 X11 显示器的完整尺寸和 `(0,0)` 原点，
并在每次发送前重新校验窗口几何与焦点。登录确认用的约 `280x380` 小窗口不会被强行放大；
确认完成后主窗口才进入全屏布局。该默认值由 `run.sh install-services` 生成的
`data/wechat-ai/native-config.yaml` 写入；如需诊断旧布局，可在该文件的 `rpa.window.fullscreen`
显式设为 `false`，然后只重启 `wechat-points-bot.service`。

金山登录会给出一次性授权链接，在自己的电脑或手机打开即可。首次使用先设置 Linux 密钥链密码（不是微信/WPS 密码）；Token 保存在服务账户的系统密钥链中。`check-recipient` 只核对“萌友小酒馆0群-内幕群丨关注值班表”的固定群 ID 和同名歧义，不发消息。

生产服务器重建过的专用密钥链使用随机解锁密钥，保存在 `.runtime/linux/keyring-unlock.secret`（服务用户所有，权限 `600`）；密钥链服务启动后自动解锁，重启服务器不再要求手工输入密码。没有此文件的安装仍使用手工解锁流程。该文件不是金山 Token，但能解锁本机密钥链，需按凭据保管，不提交、不打包、不输出到日志；共享 root 可以读取本机凭据，文件权限无法隔离 root。

忘记旧密钥链密码时，仅备份并移出服务账户的 `login.keyring`，不要删除整个密钥链目录。旧文件保存在 `.runtime/linux/keyring-backups/`，只有重新找回旧密码才能读取其内容。重建新密钥链后重新运行金山授权，只重启密钥链服务；微信与采集机器人保持运行。

## 每日使用

先生成本地文件，检查日志末尾的异常和分群车次表，再上传：

```bash
bash tools/linux/publish_points_online.sh -Trust -LocalOnly
bash tools/linux/publish_points_online.sh -Trust
```

## 实时积分表

首次启用或需要重建实时状态时，写入正式积分表、队长表和当天分析快照：

```bash
bash tools/linux/run.sh realtime-bootstrap
```

安装服务后，新的报分消息会立即从文案池随机选择一条“已收到”提示；可唯一确认原发送者的群昵称时，会原生 @ 该成员。随后从最后一条报分或撤回消息起等待 60 秒，合并重算当天数据；同一文案池相邻两次不会重复。积分正式表和队长开车统计使用同一份持久化日快照并依次上传。原报分群收到不带来源标注的“积分（变化）/指挥官”两列结果；这类完成消息不 @。内幕群不接收“已收到”提示，只接收带来源、保留场均分的详细核查副本。撤回消息无条件作废：原群会先收到随机提示，并在可唯一确认原发送者群昵称时原生 @ 该成员；内幕群保留无 @ 的撤回副本，后台重算且不进入异常清单。若该消息此前已经计分，重算完成后再向原群返回撤销后的积分变化，并向内幕群发送带来源的详细副本。待确认、队长异常、重复列或运行失败只向内幕群发送对应车次的文字缺失情况，不发送附件。别名、队长确认、群组和赛季配置变化会触发当天重算。文案池、发送时刻和发送目标位于 `config/在线积分表.json` 的 `realtime_messages`。定时公告按群独立检查：距该群上次成功公告不足 10 条用户消息时，跳过该群。

`scheduled_extra_rooms` 是公告专用群列表；当前的双打 3 群会采集消息和成员活跃度以判断公告静默期，但不会写入 `群组简称表.csv`，也不参与积分、车次或排行榜。修改该列表后运行 `bash tools/linux/run.sh install-services`，再只重启采集机器人：`sudo systemctl restart wechat-points-bot.service`。不要重启 `wechat-points-wechat.service`（微信客户端），无需重新登录。

```bash
systemctl status wechat-points-realtime.service
journalctl -u wechat-points-realtime.service -n 100 --no-pager
```

默认统计北京时间的前一天，处理群组简称表中的所有群。两份发布源文件、分群明细和异常清单在 `outputs/online/`；被更新的文件先备份到 `history/日期.zip`。

本地发布源保留完整历史；同目录的 `*-云端精简版.xlsx` 只保留当前赛季明细及各赛季排行榜，正式上传使用精简版。单打、双打、车夫表使用相同规则。重算历史日期不会把旧赛季明细重新放回云端，换季后自动移除已结束赛季的云端明细。本地完整文件和采集库仍是历史重算、核查与备份的依据。

机器人综合“查询”在原有统计后另列胜率、夺冠率；有达标成就时再列一行成就。指标直接读取与排行榜同批生成的本地快照，不随查询重新扫描历史；单打、双打分别计算，奖惩局数不影响比例。旧快照或个人名次不完整时省略无数据的比例，下一次重算自动补齐快照；已核实的成就仍可显示。查询积分、查询场次、查询车夫保持简洁。

7 群单独保存规则，不影响其他群的公告。在 7 群发送 `@萌友小鹿机器人 规则` 查看；更新时发送一条多行消息：

```text
@萌友小鹿机器人 更新规则
规则正文（1..1600 字，可换行）
```

更新会整体替换旧规则并返回确认。内容保存在 `data/linux/realtime-room-rules.json`，重启后保留；7 群身份按群组简称表的“7”精确确定。指令别名不加入帮助菜单：`计分板、积分板、计分表、积分表、记分牌、记分版、记分器、记分饭、计分、接龙` 与 `记分板` 相同；`发车接龙` 仍用于发起接龙。`喊人、帮忙叫人、帮忙拉人` 仅提示联系管理员，不会实际通知成员。

赛季积分榜另列胜率、夺冠、夺冠率及三项成就。单打前四、双打前两组为胜场；第一名为夺冠。比例只使用实际有个人名次的对局，奖惩局数不参与计算。“连胜”“连冠”“连八”分别显示本赛季已核实的最高连续次数，门槛为 7、3、3，未达到时留空；连八按单打第八名、双打第四组计算。三列成就只存数字，按次数应用三段条件色阶，连八使用红色；夺冠、夺冠率使用相同色阶。排行榜使用两行表头：三项成就上方合并为“成就”，其他表头纵向合并，场均分和括号说明分行显示。表头使用各自色阶的最深色，排名列的色阶方向保持不变；空白数据统一为灰色，真实的 0 仍使用色阶。按车次时间串联跨日、跨群的个人记录，没有参与的车次不打断连续记录，未知个人名次会打断。封档 S1、S2 保持原样。S3 的固定历史基线缺少个人名次，无法完整还原的个人胜率、夺冠和夺冠率留空，成就只展示自动统计期内已核实的连续对局。
同时更新 `outputs/online/微信群成员变动.xlsx`：`按日汇总` 统计进群、重新进群、退群、净变化与昵称变更，`退群名单` 只列当前仍不在群的成员。系统首次看到的整群成员只作为基线；之后首次出现的成员才记为进群。退群需连续两次（默认间隔 5 分钟）成员名单缺失后确认，无法区分主动退群与被移出。

- `-Date 2026-09-01`：指定统计日，按赛季时间表归入对应赛季。
- `-Room 2` 或 `-Room 2 4`：只处理指定群，使用群组简称表中的简称。
- `-Trust`：允许中高可信匹配计分；不加时使用严格匹配。自动确认表仍保留匹配依据。
- `-LocalOnly`：不上传，也不发送异常通知。

在 0 群发送完整指令 `@萌友小鹿机器人 查询成员`，机器人会即时重算并把上述成员变动表发回 0 群。额外文字或其他群的同名指令不会触发，同一条消息重启后也不会重复响应。

## 登录掉线邮件

收件人：`356929932@qq.com`。使用专用邮箱的 SMTP/IMAP 授权码，不使用邮箱登录密码。

在服务器 `.runtime/linux/login-mail.env` 填写以下字段；文件仅允许服务用户读取（权限 `600`），不要提交或打包：

```ini
SMTP_HOST=发件服务的SMTP地址
SMTP_PORT=加密端口
SMTP_SECURITY=SSL
SMTP_USERNAME=发件账号
SMTP_PASSWORD=SMTP授权码
SMTP_FROM=发件邮箱
IMAP_HOST=收件服务的IMAP地址
IMAP_PORT=加密端口
IMAP_SECURITY=SSL
```

IMAP 默认复用 SMTP 的账号和授权码；也可另填 `IMAP_USERNAME`、`IMAP_PASSWORD`。两种协议都只允许 `SSL` 或 `STARTTLS`。资料填写并测试后，将 `config/linux_service.toml` 的 `[login_email].enabled` 改为 `true`，执行 `bash tools/linux/run.sh install-services` 安装监控。注意此命令也按 `[schedule].enabled` 更新定时发布状态。

每分钟检查一次，连续两次发现退出/登录界面后先发送纯文字告警，不生成二维码。值班人从授权邮箱回复，且主题或正文第一行严格等于“可以登录”后，服务器才关闭登录窗口以外的微信窗口、刷新二维码，并发送只包含二维码区域的截图。`approval_senders` 允许指定多个授权邮箱，当前为 `356929932@qq.com` 和机器人发件邮箱 `song383772265@qq.com`；未配置时只接受收件邮箱。告警和二维码始终发送到 `recipient`（`356929932@qq.com`），不随回复者改变。授权只接受本次告警建立的邮箱 UID 水位之后的新邮件；旧邮件、其他发件人和引用正文不会触发。二维码过期时可再次回复“可以登录”刷新。邮件监控独立于微信采集服务，SMTP/IMAP 未配置时默认关闭。

## 报分对象切换

北京时间 **2026-09-04 00:00** 起使用 `@萌友小鹿机器人`。9 月 3 日提前使用新对象，或切换后继续使用 `@隐蔽之裤#566925`，均保留车次但整车暂停积分/名次/参与局数；`-Trust` 不会放行。队长开车次数仍按所有车统计。异常与原有异常一起发送到内幕群（发布时，非 LocalOnly）。

核实后，在 `data/报分消息确认表.csv` 填写 `群ID,消息ID,确认`，其中“确认”填“是”，再重新生成对应日期即可。消息 ID 可使用 `msg-123456789` 文本格式。这里只解除该消息的报分对象限制，人员 ID 仍遵循原有匹配规则；撤回消息不能通过此表恢复积分。

## 积分定时计算（已停用）

日常积分由实时服务更新，不再启用整日积分定时任务。实时服务最多每 6 分钟生成并同步一轮；
等待中的报分和云文档上传时间会显示在机器人查询结果中。保持 `config/linux_service.toml`：

```toml
[schedule]
enabled = false
time = "00:00:01"
timezone = "Asia/Shanghai"
trust = true
upload = true
rooms = []
```

修改服务配置后重新安装服务：

```bash
bash tools/linux/install_services.sh
systemctl is-enabled wechat-points-publish.timer  # 应为 disabled
systemctl is-active wechat-points-publish.timer   # 应为 inactive
```

需要人工重算历史日期时仍可使用上面的发布命令。发布流程串行执行，防止与实时发布重叠。

成员活跃度统计是独立任务，输出 `outputs/activity/微信群成员活跃度统计.xlsx`。在同一配置文件的
`[activity]` 中分别设置 `enabled`、`time`、`rooms` 和 `trust`。时间支持 `HH:MM` 或
`HH:MM:SS`；活跃度统计当前为每天北京时间 `00:00:01`，并允许服务器停机后补跑。然后重新执行
`bash tools/linux/install_services.sh`。

活跃度任务不重新解析历史报分。发言数据从采集库聚合；内战场次、最后内战时间和未打内战名单
复用 `data/linux/realtime-snapshots/` 的每日积分快照，早期缺少快照的日期读取已有分群日表。
保留用户统计、仅七天用户统计、未发言名单、未打内战名单四张表；缺失覆盖会明确提示，
不会把未统计当成零场。`trust` 参数仅为旧命令兼容保留，不改变已经登记的快照结果。
默认发言统计截至运行时刻，内战统计截至昨日末，避免午夜任务等待当天尚未生成的快照；
表内分别注明统计区间。显式传入 `--date` 时，两项均截至所选日期末。

`activity.service` 和 `publish.service` 共享 `wechat-points-batch.slice` 的整机 85% CPU 上限。
例如两核服务器生成 `CPUQuota=170%`（systemd 的 100% 表示一核），两个任务同时运行也共用
这个额度，至少不占用剩余 15% 的 CPU 容量。实时服务、采集服务和微信客户端位于该限制之外；
这不是对其他系统进程的资源承诺。重新安装服务时按当前可用 CPU 核数生成额度。
手工运行 Python/发布脚本不会自动加入此 slice，需要限额时使用对应 systemd 服务入口。

`activity.send_to_group = true` 时，生成后将 Excel 发到内幕群（0群），不上传金山文档。
同一天成功发送后不重复发送；回执不明确时先人工核查，不自动重试。命令行仅生成本地文件，
加 `--send-to-group` 才发群；发送记录位于 `data/linux/activity-delivery.json`。

也可随时手工执行：

```bash
systemctl start wechat-points-activity.service
systemctl status wechat-points-activity.service
```

实时服务发现待确认车、队长未识别、重复车或发布失败时，只向“萌友小酒馆0群-内幕群丨关注值班表”发送对应车次、消息 ID、未登记人数和缺失 ID，不发送文件。撤回不算异常；撤回发生时原群先收到提示（可唯一确认时 @ 原发送者），已计分时还会在重算完成后返回撤销变化。

发布失败在自动重试期间只写日志。连续 3 轮仍失败时，才向内幕群提示一次快速重试已耗尽，随后每 15 分钟检查恢复；消息、积分文件和待处理任务始终保留。新报分不会重置失败轮数或推迟重试。云端上传超时会先核对实际文件哈希，包括最后一次尝试；云端已经成功更新时不提示失败。核查通知本身失败不会触发重复计算或上传。

手工运行完整发布命令时，异常处理仍会生成：

- 简短异常摘要，以及当日总车数、待确认车数、未登记人次。同一人在不同车中分别计次；`X` 作废席位单列。
- `异常附件-日期.zip`：本次积分发布源、队长发布源、分群明细、跨群汇总、生成状态文件和异常清单。若生成中途失败，只包含本次已成功生成的文件，并注明统计不完整。

`-LocalOnly` 也会生成异常 ZIP，但不发消息；没有异常不打包、不通知。附件不包含登录信息、数据库、其他日期的明细或 `history` 历史包。发布源本身仍保留赛季历史 sheet。

通知按固定群 ID 匹配，文字和附件发送前均校验群聊类型和同名歧义。同一批异常不重复通知，任一步发送结果不明都不自动重发；发送记录保存在 `data/linux/notification-attempts.json`。

实时文字回执和接龙卡片另外通过采集库核对实际发送群。切群或发送失败会清除会话缓存；同群连续发送只比较标题小区域像素，不增加固定等待。标题 OCR 只读取首行，不能用值班说明中的群号作为落点依据；旧版像素参考会重新校准，空白截图不能成为参考。

最近会话回退先比较已校准的标题像素，整轮未命中才用 OCR 恢复失效参考。侧栏 OCR 把群名与消息预览合并时，仅用开头群名定位候选，点击后仍须验证实际会话标题。接龙提交按钮缓存先经按钮附近的小区域 OCR 确认，失效时重新定位；提交后也只检查按钮附近，避免整张编辑器识别拖慢发送。

普通文字超过 40 秒仍未采集到时，先等待发送任务和消息采集队列全部处理完，再告警并最多重发一次；发送超时也保留核验记录。接龙卡片结果不明时仅告警，不盲目重复发起。晚到消息仍会修正核验状态。服务重启后只恢复积分结果，过时的查询、接龙和记分板不补发。

<details>
<summary>重启、授权和日常排查</summary>

- **服务器重启后**，有 `.runtime/linux/keyring-unlock.secret` 的专用密钥链自动解锁；其他安装运行 `bash tools/linux/run.sh unlock-keyring`。未解锁时不能自动上传；不能仅凭定时器已启用判断上传可用。
- 微信掉线需要再次 `login` 扫码。授权过期需要再次运行 `kdocs_login.sh`。
- 切换客户微信后，确认该账号已加入通知群，再运行 `check-recipient`；找不到固定群时停止发送，不会改发个人号或其他同名群。
- 密钥链解锁使用首次设置的密码，不是 WPS 密码；输错可重试，不要删除密钥链文件。提示服务冲突时请管理员重启 `wechat-points-keyring.service`，再解锁。
- CentOS 旧版密钥链首次创建后若提示 `Password accepted` 但状态不可用，管理员执行一次 `systemctl restart wechat-points-keyring.service`，再用相同密码运行 `kdocs_login.sh`；不用重新设置密码。
- 检查依赖：`bash tools/linux/run.sh doctor`。
- 检查采集：`journalctl -u wechat-points-bot.service -n 80 --no-pager`。
- 查看采集状态：`.venv/bin/python -m wechat_group_stats.stats_cli status`。
- 修改别名、赛季、奖惩、历史确认或在线文案后无需重启；下一次查询或重算会重新读取。
- `config/赛季时间表.csv` 的最新赛季默认将“结束日期”填为 `未定`（留空也可），持续计分，排行榜保持“正在进行”。确定换季时，先填旧赛季的实际结束日期，再新增下一赛季及其开始日期；新赛季的结束日期继续填 `未定`。未定赛季不能封档，也不能放在其他赛季之前；系统不会自行推算换季日期。
- 若赛季跨年，后续年份的每日页和双打明细会带年份，例如 `S4(2027.1.1)`，避免覆盖原有月日相同的记录。
- 修改采集插件、机器人适配代码或采集群列表时，只重启 `wechat-points-bot.service`；微信客户端保持在线，不需要扫码。首次部署做全历史回填；已有完成水位的后续重启仅回查最近一小时重叠区间。
- 修改 `config/linux_service.toml` 的服务或定时配置后运行 `install_services.sh`，再重启受影响的后台服务；安装服务本身不会主动拉起微信界面。
- 只有切换微信账号、微信掉线或升级微信客户端时才操作 `wechat-points-wechat.service`，并准备手机确认登录。当前生产已验证微信 Linux `4.1.13.9`；后续升级应先备份登录目录并重新验证数据库密钥扫描和原生群接龙。
- 金山授权失效时重新运行 `kdocs_login.sh`，不需要重启微信或采集机器人。
- 不要把 `.runtime/linux/service.env`、微信数据库、密钥链或 SSH 凭据放进 Git、交付包或日志。
- 新群同时加入 `config/群组简称表.csv` 和登录账号的群聊，再运行 `install_services.sh`、重启 `wechat-points-bot.service`。采集从本机可读的微信记录开始，不保证补回未同步的历史消息。

#### 高风险：实时 Hook

`wechat-points-rt-hook.service` 会通过 Frida 修改正在运行的微信进程内存，默认必须保持
`disabled` 和 `inactive`。正常采集使用微信消息库及采集库的 WAL 监听，不依赖 Hook。
未经负责人对本次操作作出明确批准，不得创建批准标记、启动、启用或重启 Hook 服务。

批准只针对单次诊断窗口。获批后由管理员临时创建
`/run/wechat-points/rt-hook-approved` 并手工启动；诊断结束立即停止服务、删除标记并再次
确认服务仍为 disabled。服务器重启会自动清除 `/run` 中的标记。

</details>

<details>
<summary>迁移数据与系统兼容性</summary>

- 保留 `config/` 中别名、群组简称、奖惩、赛季、在线表配置，以及 `data/` 中历史积分源表和固定基线。
- 延续已有积分时还需迁移两份发布源工作簿和对应 `.state.json`；消息历史通过 SQLite 在线备份迁移采集数据库。不要直接复制正在写入的 `.db`，不要带入其他账号的微信登录数据库。
- CentOS Linux 8 已停止维护。安装脚本要求现有 BaseOS/AppStream/EPEL 可用，不自动替换软件源、不关闭 SELinux、不替换 glibc。可参考 [CentOS 官方停止维护说明](https://www.centos.org/centos-linux-eol/)。
- 微信仍需要虚拟显示和 RPA/OCR 运行时；原生部署不代表没有图形进程开销。已限制计算线程和并发下载，不持续跑视觉消息识别。
- 上游 `lib/wechat-ai` 保持原样；系统服务仅在自身挂载命名空间中提供 `/config` 兼容路径。
- Linux 启动适配层会跳过 CentOS 的高地址内核映射，密钥扫描只针对当前账户的微信进程，避免地址溢出和误扫统计进程。

</details>

<details>
<summary>补充：仅导出积分明细</summary>

```bash
bash tools/linux/export_points_excel.sh -Trust -Date 2026-09-01
bash tools/linux/export_points_excel.sh -Trust -Room 2 -Date 2026-09-01
```

不指定日期时才分析全历史；大数据量请优先指定日期。该命令不上传、不发异常消息，结果在 `outputs/points/`。

</details>
