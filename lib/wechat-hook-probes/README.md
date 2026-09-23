# 旧版微信 Hook 探针

这里保存早期用于定位 Linux 微信内存结构的实验探针和版本配置，仅供历史排障参考。

它们不是当前生产消息采集链路的一部分，也不会被 systemd 服务启动。生产以
`src/plugins/group-stats-plugin` 写入的采集数据库为权威数据源；高风险实时 Hook
实验位于 `lib/wechat-rt-hook`，默认保持停用，启用前必须获得明确批准。
