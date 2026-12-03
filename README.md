# 萌友小鹿机器人

面向炉石传说酒馆战棋群聊的微信机器人与积分系统。它从微信群消息中识别接龙、报分、撤回和成员变化，自动完成积分计算、排行榜发布、异常核查与群内查询。

## 开源协议

本项目自有代码采用 [GNU Lesser General Public License v3.0（LGPL-3.0-only）](LICENSE)。LGPL v3.0 的补充条款应与 [GNU GPL v3.0 全文](COPYING) 一并阅读。

`lib/` 中的上游项目及其他第三方组件保留各自的许可证。

## 能做什么

- 实时采集配置群聊的消息、群昵称和成员变化。
- 识别八排、周日叠加和双打模板，支持缺失成员反推、别名归一和跨群去重。
- 撤回或人工作废的报分会失效，不继续计入排行榜。
- 生成分群核查表、赛季积分榜、双打积分榜和队长开车统计。
- 按节流规则更新 WPS/KDocs 在线文档，并在群内返回积分变化和待确认信息。
- 支持积分、场次、车夫、别名、公告、接龙和娱乐指令。

## 工作方式

```text
Linux 微信
   │
   ▼
wechat-ai + 群消息采集插件
   │
   ▼
SQLite 采集库（权威消息记录）
   │
   ├── 实时分析与群内回复
   ├── Excel 核查文件
   └── WPS/KDocs 在线排行榜
```

生产环境使用 CentOS 8.4、x86_64 和 systemd 原生运行。Windows/Docker 方案保留用于本地测试和交付验证，不作为生产发布端。

## 快速入口

- [Linux 安装与运维](docs/operations/linux.md)
- [Windows 与 Docker 测试](docs/operations/windows-docker.md)
- [Windows 交付版使用说明](docs/operations/windows-delivery.md)
- [小酒馆网站与多人内战大厅（已弃用演示）](docs/operations/tavern-web.md)
- [系统架构](docs/architecture.md)
- [文档导航](docs/README.md)

开发环境：

```bash
git submodule update --init --recursive
uv sync --locked
PYTHONPATH=src/plugins/group-stats-plugin/src uv run --with pytest pytest tests -q
```

## 目录结构

| 目录 | 用途 |
| --- | --- |
| `src/wechat_group_stats/` | 积分、工作簿、实时机器人和 Linux 服务源码 |
| `src/plugins/` | 安装到 wechat-ai 的采集插件源码 |
| `src/web/` | 已弃用：小酒馆网站演示（首页、多人内战大厅），不部署、不维护 |
| `config/` | 群组、赛季、别名、奖惩和在线文档配置 |
| `deploy/` | Docker 等部署构建文件 |
| `tools/` | Windows 工具、Linux 运维入口、交付构建和迁移工具 |
| `lib/` | 固定的上游源码和第三方辅助依赖 |
| `docs/` | 运维、架构、开发和历史文档 |
| `tests/` | 自动化测试 |

账号数据库、登录凭据、运行日志和生成的工作簿不会提交到仓库。生产服务位于 `/opt/wechat-points`；任何生产变更都必须先通过测试并提交 Git，再同步到服务器。

## 上游与安全

微信接入基于 [ChisBread/wechat-ai](https://github.com/ChisBread/wechat-ai)，以 Git submodule 固定在 `lib/wechat-ai`，本项目不直接修改上游源码。

`lib/wechat-rt-hook` 属于高风险实验能力，默认停用；没有明确批准不得启用。常规生产采集不依赖它。
