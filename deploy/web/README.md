# 内战网站独立服务（已弃用演示）

> **已弃用：仅为演示（demo）。** 小酒馆网站不属于生产服务，不再维护或扩展，不要在生产服务器部署或对公网开放。身份只是用户自填的战网 ID，没有真实认证，任何人都可以冒用他人的战网 ID 操作房间。

服务只读取前端 `src/web/`，只写入 `data/web/tavern.db`。它不访问微信账号、采集库、积分表或机器人，不会自动向群发消息。身份为用户自填战网 ID，浏览器的 HttpOnly 会话保存 90 天；队长权限绑定这个浏览器会话。换浏览器或清除 Cookie 后不能凭相同战网 ID 找回队长权限。

## 本机验证

Windows 开发目录只用于本地验证：

```powershell
uv run python -m wechat_group_stats.tavern_web --host 127.0.0.1 --port 8765 --database data/web/tavern.db
```

打开 `http://127.0.0.1:8765/`。生产部署必须在 `/opt/wechat-points` 的已提交、干净工作副本进行，不能从 Windows 发布。

如果网站与其他站点共用 `web.pinkyudeer.asia`，小酒馆使用独立的 `/meng` 前缀：主页为 `https://web.pinkyudeer.asia/meng`，房间链接为 `https://web.pinkyudeer.asia/meng?r=六位短码`。服务同时保留根路径，方便本机检查。反向代理必须保留 `/meng` 前缀，不能把请求改写到现有站点的 `/api`。

## Linux 安装

以下命令仅用于生产服务器；先完成依赖安装与已提交版本同步，并按主运维流程记录、核验 `.runtime/deployed-commit`。本服务独立于现有微信服务，不需要重启微信客户端或采集机器人。

```bash
cd /opt/wechat-points
git status --short
uv sync --frozen
sudo install -d -o wechatpoints -g wechatpoints -m 0700 /opt/wechat-points/data/web
sudo install -m 0644 deploy/web/wechat-tavern-web.service /etc/systemd/system/wechat-tavern-web.service
sudo systemctl daemon-reload
sudo systemctl enable --now wechat-tavern-web.service
curl --fail http://127.0.0.1:8765/api/health
```

默认只监听服务器回环地址，不开放公网端口。`tools/linux/tavern_web.sh` 也可在 Linux 手工运行，接受相同 CLI 参数。

更新网站或后端时只重启这个独立服务：

```bash
sudo systemctl restart wechat-tavern-web.service
sudo systemctl status wechat-tavern-web.service --no-pager
sudo journalctl -u wechat-tavern-web.service -n 50 --no-pager
curl --fail http://127.0.0.1:8765/api/health
```

systemd 把微信数据目录、账号的 `xwechat_files`、配置/缓存/密钥链目录、`.runtime` 和 `.env` 标记为不可访问，只允许数据库目录写入。家目录保持只读，因为 uv 的 Python 解释器可能位于 `.local/share/uv/python`；如生产解释器或微信数据目录使用了其他位置，安装前对应调整 unit 路径。SQLite 使用 WAL、5 秒锁等待，每次操作关闭连接；写入使用即时事务与 revision 乐观锁。禁止把数据库或 Cookie 加入 Git、发布归档、截图或日志。

如以后增加同源反向代理，应保留 `Host`、设置 `X-Forwarded-Proto`，并继续仅让本机访问 uvicorn。变更 API 严格校验 Origin；跨域页面和缺失 Origin 的写入请求会被拒绝。

Nginx 可在现有 `web.pinkyudeer.asia` HTTPS server 块中加入：

```nginx
location = /meng { return 307 /meng/; }
location ^~ /meng/ {
    proxy_pass http://127.0.0.1:8765/meng/;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
}
```

加载配置后，用 `curl --fail https://web.pinkyudeer.asia/meng/api/health` 和带 `?r=` 的房间链接检查。
