# 源代码

- `wechat_group_stats/`：主应用包，负责统计、工作簿、机器人指令和服务运行。
- `plugins/group-stats-plugin/`：安装到 wechat-ai 的消息采集插件，是独立 Python 包。
- `web/`：**已弃用的演示**，萌友小酒馆首页与多人内战大厅（HTML/CSS/JavaScript）；独立 SQLite 服务入口为 `wechat_group_stats/tavern_web.py`。

构建生成的 `build/`、`*.egg-info/` 和 `__pycache__/` 不属于源码，不应提交。
