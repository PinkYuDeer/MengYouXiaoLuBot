# Claude / AI 开发入口

开始工作前依次阅读：

1. 根目录 `AGENTS.md`：生产边界、提交与部署硬规则。
2. `docs/architecture.md`：当前目录结构和数据流。
3. `docs/operations/linux.md`：生产服务与登录操作。

主源码位于 `src/wechat_group_stats`，采集插件位于 `src/plugins/group-stats-plugin`。第三方依赖位于 `lib`，不要直接修改 `lib/wechat-ai`。阶段性审计和旧路径只保存在 `docs/archive`，不能当作当前操作手册。

完整测试命令：

```bash
PYTHONPATH=src/plugins/group-stats-plugin/src uv run --with pytest pytest tests -q
```
