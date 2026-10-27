# 小酒馆网站（已弃用演示）

> **已弃用：仅为演示（demo）。** 小酒馆网站不属于生产服务，不再维护或扩展，不要在生产服务器部署或对公网开放。身份只是用户自填的战网 ID，没有真实认证，任何人都可以冒用他人的战网 ID 操作房间。

首页介绍社群，提供比赛报名、KOOK 和八份群资料入口。内战大厅支持多人上车、队长登记出局、结算复制；完赛后进入历史房间。

## 本地查看

在项目根目录运行：

```bash
uv sync --locked
uv run wechat-tavern-web --host 127.0.0.1 --port 8765
```

打开 `http://localhost:8765/`。不要直接双击 HTML：多人房间需要 Python 服务。

1. 登记完整战网 ID，创建一辆车或点击上车。
2. 复制房间链接，邀请其他玩家；每人使用自己的浏览器会话。
3. 满 8 人后，队长开始本局。单打从第 8 名开始点击出局；双打从第 4 组开始。最后一人／组自动为胜者。
4. 点错用“撤销最后一步”，核对后确认完赛。
5. 复制结算消息到对应微信群，重新在微信中真正 @ 萌友小鹿机器人。

周日的单打默认叠加，创建时可更改。双打仍用日常 8 / 6 / 4 / 2 分；周日不会叠加。报分标题自动加入房间号，区分同人连续开的不同车。

房间分享使用六位短码，例如 `http://localhost:8765/?r=FFKPPZ`；打开后会直接进入对应房间。

## 服务器 localhost

独立服务：`wechat-tavern-web.service`，只监听 `127.0.0.1:8765`。暂不配置公开域名，不开放防火墙，不改现有微信或网站服务。

```bash
# 先测试并提交，再同步已提交文件到 /opt/wechat-points
cd /opt/wechat-points
sudo install -d -o wechatpoints -g wechatpoints -m 700 data/web
sudo install -m 644 deploy/web/wechat-tavern-web.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now wechat-tavern-web.service
curl http://127.0.0.1:8765/api/health
```

在自己的电脑建立 SSH 转发后，打开本机转发端口即可查看服务器网站。正式向其他玩家开放前，需要确定 HTTPS 域名及身份验证／管理方案。

## 数据与权限

- SQLite：`data/web/tavern.db`，和微信采集库完全隔离。备份使用 SQLite 在线备份，不能只复制运行中的 `.db` 而遗漏 WAL。
- 战网 ID 是自填身份，尚未验证账号归属；本版不要直接用作兑奖或赛事资格的身份凭据。
- 队长权限绑定创建车次时的浏览器 Cookie，不因别人填写相同 ID 转移。请勿清除 Cookie；换设备没有自动恢复队长权限。
- 已上车的人不能同时参加第二辆未完赛车。队长先取消或完赛，队员先退车或完赛，才能切换身份。
- 成绩只在网站保存，尚未直接提交机器人、上传排行榜或发送微信群消息。以群内的实际报分为准。
- 图片内容已提炼为网页文字；旧活动日期、金额和 S3 奖励不作为当前承诺。群规模为社群资料口径，不是实时成员统计。

## 开发

前端在 `src/web/`，使用无构建依赖的 HTML/CSS/JavaScript。后台为 `src/wechat_group_stats/tavern_web.py`。页面每 2 秒同步，后台隐藏时暂停轮询；视差仅在滚动或鼠标变化时更新，支持减少动态效果。

```bash
node --check src/web/app.js
node --test tests/web/model.test.cjs
PYTHONPATH=src/plugins/group-stats-plugin/src uv run --with pytest pytest tests -q
```

美术资产与生成提示见 [网页美术说明](../development/tavern-art.md)。
