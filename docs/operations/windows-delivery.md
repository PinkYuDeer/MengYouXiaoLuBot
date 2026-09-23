# Windows 交付版

## 日常流程

1. 双击 `tools/windows/02-start-login.cmd`，确认微信已登录并保持采集运行。
2. 双击 `tools/windows/05-publish-online.cmd` 先生成本地结果；交付版默认不上传在线文档。
3. 查看 `outputs/online/` 中的积分发布源，以及 `points-2-日期.xlsx` 等分群核查表。
4. 日志无异常、待确认内容已核对后，再按管理员约定执行正式上传。

首次使用运行 `tools/windows/01-setup.cmd`；完整导出运行 `tools/windows/03-export-all.cmd`；停止本地采集运行 `tools/windows/04-stop.cmd`。

## 常用参数

直接运行 PowerShell 工具时可以使用：

```powershell
.\tools\windows\publish_points_online.ps1 -Trust -LocalOnly
.\tools\windows\publish_points_online.ps1 -Date 2026-09-01 -Trust -LocalOnly
.\tools\windows\export_points_excel.ps1 -Room 2 -Date 2026-09-01 -Trust
```

- `-Trust`：接受达到中、高可信度阈值的匹配，并将它们列入“自动确认”。
- `-Date`：只重算指定北京时间日期；不填时使用默认业务日期。
- `-Room`：只生成指定群；不填时处理群组简称表中的全部群。
- `-LocalOnly`：只生成本地文件，不上传 KDocs，也不发送群通知。

## 核查重点

先看日志末尾的待确认车、队长异常和重复车摘要。再打开分群文件：

- “车次表”展示每车的接龙、报分过程和最终消息。
- “待确认”保存尚不能可靠归属的玩家，不会静默计分。
- “自动确认”保存 `-Trust` 接受的非精确匹配，便于抽查。
- 可用消息 ID 到“全部消息”查找上下文，也可复制消息正文片段回微信群搜索。

不要提交或转发 `.env`、`data/wechat-ai/`、`.runtime/` 和包含真实群消息的 `outputs/`。
