# 项目工具

- `linux/`：生产服务器安装、服务管理、导出和发布入口。
- `windows/`：本地测试、Docker 启停、导出和 `-LocalOnly` 发布工具。
- `delivery/`：无凭据 Windows 交付包构建器。
- `migration/`：一次性历史数据迁移工具。
- `legacy/`：已经退出主流程但仍保留参考的旧工具。

业务运行逻辑不放在这里；可复用代码应位于 `src/`。
