# 系统架构

## 运行链路

系统分为三个边界清晰的部分：

1. `lib/wechat-ai` 负责连接 Linux 微信并提供插件运行环境。
2. `src/plugins/group-stats-plugin` 在 wechat-ai 进程内采集消息、成员、群昵称和撤回事件，写入 `data/wechat-ai/group_stats/group_stats.db`。
3. `src/wechat_group_stats` 只读分析采集库，构建车次与赛季数据，并负责 Excel、KDocs 和群内回复。

采集库是唯一权威消息记录。实时唤醒机制只负责提示“可能有新消息”，最终内容、有效性和撤回状态仍以采集库为准。

主机侧按日期请求撤回复核时，只写入同目录的 `recall_reconcile_requests.db` 请求队列，由采集插件处理并回写结果；`group_stats.db` 始终只有采集插件一个写入者。

## 源码与辅助组件

- `src/wechat_group_stats`：主 Python 包，通过 `pyproject.toml` 暴露统计、发布、实时服务和运维命令。
- `src/plugins/group-stats-plugin`：独立可安装插件；Linux 以 editable 模式装入 `.venv-bot`，Docker 在镜像构建时安装。
- `lib/wechat-ai`：固定版本的上游 submodule，只作依赖和审查基准。
- `lib/kdocs`：WPS365/KDocs CLI 安装器和接口参考，不保存授权信息。
- `lib/wechat-rt-hook`：高风险、默认停用的实验性低延迟 Hook。
- `lib/wechat-hook-probes`：更早期的 Hook 定位探针，仅作历史排障参考。

## 部署边界

生产唯一位置是 `/opt/wechat-points`。systemd 管理微信、wechat-ai、采集、实时分析、登录监控和定时任务。Windows 工作副本用于开发、测试和 `-LocalOnly` 验证；它不会自动接管生产发布。

修改采集插件后，需要重新安装插件并重启机器人服务；修改主分析代码后，只重启加载相应代码的分析服务。除非用户明确要求登录或微信本身失效，不得重启微信客户端。

## 独立内战网站（已弃用演示）

该网站只是演示，不属于生产链路，不再维护，也不应部署或对外开放。

`src/web/` 通过 `tavern_web.py` 的独立 HTTP 服务提供首页、多人房间和历史结算。
房间名单、出局顺序、会话与结算消息只写 `data/web/tavern.db`，不读写微信采集库。
SQLite 的即时事务与车次版本号负责并发校验；页面每 2 秒同步，队长操作绑定浏览器会话。
这一版由用户复制结果到微信群，尚未直接提交给机器人或排行榜发布任务。

## 数据与凭据

- `config/`：可版本化的业务配置，不应包含登录凭据。
- `data/`：模板、历史基线及本地运行数据；微信数据库和账号状态不入 Git。
- `.runtime/`：本机依赖、锁、缓存和授权客户端运行文件，不入 Git。
- `outputs/`：生成的核查表、发布源和归档，不入 Git。

KDocs Token、微信数据库、邮箱授权码和服务密钥不得进入提交、交付包或日志。
