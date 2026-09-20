# Linux 微信数据库只读接入

## 结论

生产读取器不再复制一份私有微信数据库。`wechat-points-bot.service` 使用自己的 systemd
mount namespace，把微信的整个 `xwechat_files` 数据目录重新挂载为只读；SQLCipher 以
`mode=ro` 打开原始数据库，并复用微信已经创建的可读 `-wal` 与 `-shm`。

最终只保留两类数据：

1. 微信自己的原始加密数据库、WAL 和 SHM；
2. 项目的逻辑采集库 `group_stats.db`。

此前提交 `8debc1d` 引入的私有 WAL 镜像是中间方案，已由只读 mount namespace 取代。

## 为什么可行

SQLite 3.22.0 起，只读 WAL 数据库在以下任一条件满足时可以读取：现有 `-wal/-shm`
可读、目录可写以便创建 sidecar，或使用 `immutable=1`。当前微信始终维护前一种条件，
服务器 SQLCipher 使用的 SQLite 版本也高于 3.22。

这里不能使用 `immutable=1`：微信仍在写入，immutable 会让 SQLite 假设文件永远不变，
无法作为实时读取方案。也不能另建私有 SHM：实验表明长连接会停留在旧 wal-index，直到
重新连接才看到提交。

服务器合成 SQLCipher/WAL 实验结果：

| 场景 | 初次查询 | 外部提交后同一连接 | 重开后 |
|---|---:|---:|---:|
| 整个目录严格只读，复用源 WAL/SHM | 1 | 2 | 2 |
| 主库只读、私有可写 SHM | 2 | 2 | 3 |

因此最终方案必须复用微信维护的 wal-index，同时由内核禁止机器人写入数据库树。

## 实现

- `linux_service.py` 为 bot 单元写入 `ReadOnlyPaths=<wechat_data_root>`。该挂载只在 bot
  的私有 mount namespace 生效，不影响微信进程继续写数据库。
- 同时设置 `WECHAT_REQUIRE_READONLY_DB_MOUNT=1`。`linux_bot.py` 读取
  `/proc/self/mountinfo`，按最长匹配挂载点验证数据库确实位于只读挂载上；验证失败即拒绝开库。
- SQLCipher 连接使用 `mode=ro`、autocommit、`cached_statements=0`，查询游标立即关闭，
  避免长读事务钉住旧快照。
- 主库、WAL 或 SHM 的设备号/inode 变化时才重开缓存连接。正常提交不重连。
- inotify 监听主库和 WAL 的持久变化；SHM 只监听创建、替换、删除，忽略高频 `IN_MODIFY`。
- 不使用 `immutable=1`，不复制数据库，不由项目创建或清理微信的 sidecar。

## 安全边界

`PRAGMA query_only` 和 URI `mode=ro` 是应用层防线；真正阻止 SQLite/WCDB 修改、截断源文件的
是只读 mount。生产单元若缺少该挂载，应用的 fail-closed 校验会直接报错，不会降级运行。

数据库文件身份变化检测用于正确刷新连接，不用于替代挂载保护。SQLite 连接只在 bot 进程中，
微信进程处于另一 mount namespace，仍以原来的读写权限工作。

## 验证清单

1. `systemctl cat wechat-points-bot.service` 包含 `ReadOnlyPaths=` 和
   `WECHAT_REQUIRE_READONLY_DB_MOUNT=1`。
2. bot 进程的 `/proc/<pid>/mountinfo` 中，微信数据根的最长匹配挂载为 `ro`。
3. 状态中的 `readonly_mount_required=true`，开库后
   `readonly_mount_verified_databases` 大于 0。
4. 外部消息提交后，同一 SQLCipher 连接可以读取新增记录，不产生周期性重连。
5. `data/linux/private-db-mirror` 不存在；磁盘上没有第三份微信数据库。

## 相关证据

- `live-verification.md`：长连接实时性验证。
- `sigbus-mechanism.md`：SHM 截断导致 SIGBUS 的机制。
- `shm-truncation-trigger.md`：反复开库与 SHM 截断触发条件。
- `key-scan-audit.md`：SQLCipher 取钥路径审计。
