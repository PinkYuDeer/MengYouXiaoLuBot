# 取钥路径对照审计：项目现有扫描器 vs 用户 toolkit

> 作者：keyscan-port（task-1）。只读审计，**未改动 `src/wechat_group_stats/linux_bot.py`**；
> 文中的 diff 都是"待 Lead 决定"的建议补丁。
> 时间基线：2026-09-20。

## 1. 结论摘要

1. **项目现有实现与 toolkit 方法在算法上等价**，不是"简化版"也不是"猜测版"：
   常量、正则、候选切窗、过滤规则、注册记录指针链、page-1 HMAC 判据逐项一致（§3）。
2. **实测可用**：Lead 用项目自己的扫描器在实机 4.1.13.9 上跑通
   （6.32 s、`scanned_pids=1`、`candidate_count=23`、`found_key_count=1`，结果与凭据文件吻合）。
   因此 §4 的 5 个"宽容度差异"**都不是当前取钥失败的原因**。
3. 5 个差异中只有 1 个值得考虑加固（差异 1：上游 256 MB region 上限），
   2 个属于低概率健壮性（差异 2/4），1 个纯属性能/风格（差异 3），
   1 个建议**不要改**（差异 5）。
4. 新增回归测试 `tests/test_wechat_db_keys.py`（16 个用例 + 400 条 fuzz 子用例）全绿；
   它把现有路径的常量、解码、指针链、HMAC 判据都钉死了。

## 2. 审计对象与基线

| 角色 | 位置 | 说明 |
|---|---|---|
| 常量 | `src/wechat_group_stats/linux_bot.py:22-27` | `_CONFIG_CIPHER_NAME` / `_CONFIG_CIPHER_XOR_MASK` / `_CONFIG_CIPHER_KEY_RE` |
| 解码 | `linux_bot.py:77-115` | `decode_config_cipher_keys`（XOR + 候选抽取） |
| 扫描 | `linux_bot.py:1682-1867` | `NativeSqlCipherKeyScanner`（name → 注册记录 → config → payload → HMAC） |
| 接线 | `linux_bot.py:2185-2186` | `linux_database_service.SqlCipherKeyScanner = native_scanner_class(...)` |
| 判据 | `lib/wechat-ai/src/wechat_ai_bot/services/core/linux_sqlcipher.py:46-73` | `verify_sqlcipher_page_hmac`（上游，项目实际使用） |
| 参照实现 | `.runtime/wechat-db-toolkit/wechat-db-toolkit/keyscan/config_cipher_keyscan.py` | 用户 toolkit（只读参考） |
| 参照判据 | `.runtime/wechat-db-toolkit/wechat-db-toolkit/oracle/wcdb_key.py`、`.runtime/wsl_dbprobe.py:53-67` | 与上游判据同一实现 |

## 3. 等价性证据（parity）

### 3.1 逐项对照

| 环节 | 项目实现 | toolkit | 结论 |
|---|---|---|---|
| 类名 | `_CONFIG_CIPHER_NAME = b"com.Tencent.WCDB.Config.Cipher"`（L22） | `NAME`（L30） | 相同 |
| 32 字节 mask | `d2c7442458020000004889442450488b450048844c2448488944254048584c24`（L23-26） | 同 hex（L32-35） | **逐字节相同** |
| key 正则 | `[xX]'([0-9a-fA-F]{64,192})'`（L27） | 同（L36） | 相同 |
| 候选切窗 | 起点 `0`；`len>96` 时补 `range(0, len-63, 32)` 与 `len-64`，去重（L92-99） | 同（L62-65） | 相同 |
| 过滤 | `len(set(cand)) >= 15`、非全零（项目还排除全 `0xff`） | `>= 15`、非全零（L73） | 除差异 5 外相同 |
| 去重 | 包内 `seen` 去重后返回 | 验证阶段 `dict.fromkeys` | 等价 |
| 可读区间 | `_readable_regions` 继承上游 + 有符号溢出过滤（L1839-1844） | 无大小上限（L42-52） | 见差异 1/3 |
| 注册记录 | name 引用点 `reference`，取 `reference+0x18` 为 config 指针（L1785-1788） | `ref+0x18`（L184-191） | 相同 |
| config 对象 | `config+0x90` 读 `0x28`，`+8`=payload 指针，`+16`=长度（L1791-1797） | `cfg+0x90`，`+8`/`+16`（L191-197） | 相同 |
| 长度上限 | `0 < data_length <= 4096`（L1796） | `<= 8192`（L197） | 见差异 2 |
| payload 读取 | 必须读满长度（L1818-1824） | 读到多少用多少（L199-203） | 见差异 4 |
| HMAC 判据 | 上游 `verify_sqlcipher_page_hmac` | `verify_page_hmac` | 见 §3.2 |
| 输出 key | `raw_key.hex() + salt.hex()`（96 hex，上游 L212） | `cand.hex()`（64 hex）+ 落盘脚本自行拼 salt | 等价（salt 由文件头得到） |

### 3.2 判据等价（逐行）

上游 `verify_sqlcipher_page_hmac`（`linux_sqlcipher.py:46-73`，函数体 53-73）与 Lead 的
`.runtime/wsl_dbprobe.py:53-67`、toolkit `oracle/wcdb_key.py:83-101` 是同一套：

```
page1[0:16]    = salt
mac_salt       = salt ^ 0x3A（逐字节）
mac_key        = PBKDF2-HMAC-SHA512(key32, mac_salt, 2 iters, dklen=32)
hmac_data      = page1[16 : 4096 - 80 + 16]  # = page1[16:4032]
stored_hmac    = page1[4096 - 64 : 4096]     # = page1[4032:4096]
digest         = HMAC-SHA512(mac_key, hmac_data || page_no_as_<I 或 >I)
接受条件       = digest == stored_hmac（compare_digest）
```

项目用的就是上游那份（`_match_candidate` → `verify_sqlcipher_page_hmac`），无需移植。

### 3.3 实测证据

| 证据 | 方法 | 结果 |
|---|---|---|
| 随机差分 fuzz | 3000 例：64/96/128/160/192-hex 串、大写 `X`、随机垃圾、raw key-only；分别喂项目 `decode_config_cipher_keys` 与 toolkit `candidates_from(xor_decode(blob))` | **0 例不一致**（掩码/正则/切窗/过滤完全等价，不是"看起来像"） |
| 回归测试 | `tests/test_wechat_db_keys.py`（KAT 判据、解码变体、边界拒绝、400 例子 fuzz、注入式 pipeline、无进程负例） | **16 passed + 400 subtests passed** |
| pipeline 非空证明 | 合成内存镜像跑 `scan()`：正常镜像 `candidate_count=1`、`found_keys=1`（96-hex=key+salt）；把 `+0x18` 指针挪 1 字节后 `candidate_count=0`、`found_keys=0` | 证明测试确实走注册记录→config→payload 这条路，而不是明文 fallback |
| KAT 自证 | WSL `/tmp/dbprobe/venv`（sqlcipher3 4.12.0）造随机 32 字节 raw key 的一次性库，取 page 1 | oracle(真 key)=True、oracle(错 key)=False、oracle(全零)=False；fixture 已内嵌测试（合成数据，无真实密钥） |
| 实机 | Lead：`.runtime/wsl_project_keyscan.py`（服务用户 + `CAP_SYS_PTRACE`） | 6.32 s、pids=1、candidates=23、found=1，与凭据文件一致 |
| toolkit 侧计数 | `docs/method.md` §3 | name hits=2、registration records=189、decoded payload candidates=184、5.1 s |

复现命令：

```bash
# 全量测试（含新增文件）
PYTHONPATH=src/plugins/group-stats-plugin/src uv run --with pytest pytest tests -q
# 只跑本次新增
PYTHONPATH=src/plugins/group-stats-plugin/src uv run --with pytest pytest tests/test_wechat_db_keys.py -q
# fuzz 直接内置在 test_wechat_db_keys.py::ConfigCipherDecoderTests::test_seeded_fuzz_matches_the_reference_extraction
```

## 4. 五个宽容度差异、影响与建议补丁

### 差异 1 — 上游按 256 MB 丢弃整段可读区间 ★ 唯一值得加固

- 位置：`lib/wechat-ai/.../linux_sqlcipher.py:247`
  （`if size <= 0 or size > self.max_region_size: continue`，`max_region_size` 默认 256 MB）。
  toolkit 对可读区间没有大小上限（`config_cipher_keyscan.py:42-52`）。
- 失败模式：注册记录或 config 对象恰好落在 >256 MB 的匿名映射里时，这段内存**根本不进扫描**，
  表现为 `name hits=0` 或 `decoded payloads=0`——正是"扫不到 key"的症状，且没有任何报错。
- 4.1.13.9 实际可能性：**低**。实机扫描已成功（name hits 有、23 个候选、命中 key），
  说明当前布局没有踩中；但 WeChat 的 JIT/堆映射大小随版本变化，这是唯一会"静默失效"的差异。
- 建议补丁（`linux_bot.py`，在已有 override 里抬高上限）：

```diff
--- a/src/wechat_group_stats/linux_bot.py
+++ b/src/wechat_group_stats/linux_bot.py
@@ -1839,6 +1839,12 @@
         def _readable_regions(self, pid: int) -> list[tuple[int, int]]:
             # CentOS may expose readable [vsyscall] at ffffffffff600000.
             # Python FileIO.seek takes signed off_t; this kernel mapping is not
             # user-space key storage and raises OverflowError before any read.
+            # Upstream drops any mapping larger than max_region_size (256 MB,
+            # linux_sqlcipher.py:247) while the toolkit has no such cap.  The
+            # Config.Cipher registry is small, but a large anonymous mapping
+            # that happens to hold it would be skipped silently, which is the
+            # exact failure mode this scanner must not have.
+            self.max_region_size = max(self.max_region_size, 1 << 34)
             return [(start, end) for start, end in super()._readable_regions(pid)
                     if 0 <= start < end <= (1 << 63)]
```

### 差异 2 — payload 长度上限 4096 vs 8192

- 位置：`linux_bot.py:1796`（`not 0 < data_length <= 4096`）vs toolkit
  `config_cipher_keyscan.py:197`（`0 < data_len <= 8192`）。
- 失败模式：某个 WCDB Config.Cipher 块大于 4096 字节时，指针链已经走通却被丢掉，
  表现为 `decoded_payload_count=0` 而 `registration_record_count>0`。
- 可能性：**低**。19 个库、23 个候选的实机结果说明真实 payload 不长；
  toolkit 的 8192 也只是"随手定的 sanity 上限"，两边都没有实测过长度分布（见 §5）。
- 建议补丁：

```diff
--- a/src/wechat_group_stats/linux_bot.py
+++ b/src/wechat_group_stats/linux_bot.py
@@ -1793,7 +1793,10 @@
                         data_address = struct.unpack_from("<Q", obj, 8)[0]
                         data_length = struct.unpack_from("<Q", obj, 16)[0]
-                        if not 0x10000 <= data_address < 0x800000000000 or not 0 < data_length <= 4096:
+                        # The toolkit accepts payloads up to 8192 bytes
+                        # (config_cipher_keyscan.py:197); a larger Config.Cipher
+                        # block would be dropped before decoding.
+                        if not 0x10000 <= data_address < 0x800000000000 or not 0 < data_length <= 8192:
                             continue
```

### 差异 3 — `_skip_mapping` 路径名单不同（性能，非正确性）

- 位置：`lib/wechat-ai/.../linux_sqlcipher.py:252-263` 只跳过
  `/usr/lib`、`/lib`、`/opt/venv-bot`、`/app`、`/usr/share`、`/usr/local`；
  toolkit 还跳过 `/dev/`、`[vvar]`、`[vdso]`、`[vsyscall]`、`/memfd:`、` (deleted)`、`.so`、`.dll`、`.pak`、`.dat`。
- 失败模式：两者都只影响"扫哪些内存"，不影响已进入扫描的区间。
  上游跳过 `/app`、`/opt/venv-bot`（**我方的运行时路径**，key 不会在那里），
  toolkit 跳过的是系统库/设备映射。只要 WeChat 装在 `/opt/wechat`，两边都不会漏。
- 可能性：**可忽略**；纯属扫描耗时差异（.so/.pak 映射很大且不可能有 key）。
- 建议补丁（可选，只为省时间；如果希望先缩小区间再验证，建议**暂不应用**）：

```diff
--- a/src/wechat_group_stats/linux_bot.py
+++ b/src/wechat_group_stats/linux_bot.py
@@ -1844,6 +1844,19 @@
             return [(start, end) for start, end in super()._readable_regions(pid)
                     if 0 <= start < end <= (1 << 63)]
 
+        def _skip_mapping(self, path: str) -> bool:
+            # Upstream skips our own runtime paths (/app, /opt/venv-bot) but
+            # keeps every file-backed WeChat mapping; the toolkit skips system
+            # library trees and device/memfd mappings instead.  Mirror the
+            # toolkit list: no WeChat-owned mapping is lost, and shared
+            # libraries are not scanned at all.
+            if not path:
+                return False
+            if path.startswith(("/usr/lib", "/usr/share", "/usr/local", "/lib")):
+                return True
+            return any(marker in path for marker in (
+                "/dev/", "[vvar]", "[vdso]", "[vsyscall]", "/memfd:",
+                " (deleted)", ".so", ".dll", ".pak", ".dat"))
+
         def _wechat_pids(self) -> list[int]:
```

### 差异 4 — 指针链要求读满长度，toolkit 允许短读

- 位置：`linux_bot.py:1818-1824`（`return value if len(value) == size else None`）
  vs toolkit `config_cipher_keyscan.py:199-203`（`mem.read(int(data_len))`，非空即用）。
- `/proc/<pid>/mem` 在请求范围跨映射末尾时返回**短读**。payload 若正好贴着一页/一个映射的末尾分配，
  项目会直接放弃，toolkit 会拿短 blob 继续解码。
- 可能性：**低**。libc++ 字符串都在堆中，跨映射末尾的概率很小；实机 23 个候选说明没踩到。
- 建议补丁（同时保留指针字段的宽度校验，避免短读进 `struct.unpack` 抛 `struct.error`）：

```diff
--- a/src/wechat_group_stats/linux_bot.py
+++ b/src/wechat_group_stats/linux_bot.py
@@ -1785,20 +1785,20 @@
                     decoded_payload = False
                     for reference in references:
                         pointer = self._read_process_memory(memory, reference + 0x18, 8)
-                        if pointer is None:
+                        if pointer is None or len(pointer) != 8:
                             continue
                         config_address = struct.unpack("<Q", pointer)[0]
                         if not 0x10000 <= config_address < 0x800000000000:
                             continue
                         obj = self._read_process_memory(memory, config_address + 0x90, 0x28)
-                        if obj is None:
+                        if obj is None or len(obj) < 0x28:
                             continue
                         data_address = struct.unpack_from("<Q", obj, 8)[0]
                         data_length = struct.unpack_from("<Q", obj, 16)[0]
                         if not 0x10000 <= data_address < 0x800000000000 or not 0 < data_length <= 4096:
                             continue
                         blob = self._read_process_memory(memory, data_address, int(data_length))
-                        if blob is None:
+                        if not blob:
                             continue
@@ -1817,10 +1817,13 @@
         @staticmethod
         def _read_process_memory(memory: Any, address: int, size: int) -> bytes | None:
             try:
                 memory.seek(address)
                 value = memory.read(size)
-                return value if len(value) == size else None
+                # /proc/<pid>/mem returns a short read when the requested range
+                # crosses the end of a mapping.  The toolkit decodes whatever it
+                # got; the callers above check pointer widths themselves.
+                return value or None
             except (OSError, OverflowError):
                 return None
```

### 差异 5 — 项目额外拒绝全 `0xff` 候选（建议**不改**）

- 位置：`linux_bot.py:108`（`candidate in {b"\x00" * 32, b"\xff" * 32}`）vs toolkit 只排除全零（L73）。
- 失败模式：只有"真 key 恰好等于 32×0xff"才会被误杀，概率 2⁻²⁵⁶；
  反过来，全 `0xff` 是未初始化内存的典型填充，排除它更安全。
- 可能性：**实际为零**。建议保留现状。
- 如果坚持与 toolkit 逐字对齐，diff 是：

```diff
--- a/src/wechat_group_stats/linux_bot.py
+++ b/src/wechat_group_stats/linux_bot.py
@@ -104,7 +104,7 @@
             if (
                 candidate in seen
                 or len(candidate) != 32
                 or len(set(candidate)) < 15
-                or candidate in {b"\x00" * 32, b"\xff" * 32}
+                or candidate == b"\x00" * 32
             ):
                 continue
```

## 5. 建议与优先级

| 优先级 | 差异 | 动作 |
|---|---|---|
| P2（可选加固） | 差异 1（region 256 MB 上限） | 值得应用：唯一"静默漏区间"的差异，改动 1 行 |
| P3（可选） | 差异 2（4096→8192） | 可应用：语义上更接近 toolkit，风险近乎零 |
| P3（可选） | 差异 4（短读） | 可应用：须连同指针宽度校验一起改 |
| P4（不做） | 差异 3（`_skip_mapping`） | 只影响耗时；在实机扫描已 6 s 的情况下收益很小 |
| 不建议改 | 差异 5（全 0xff） | 保留更严格的项目实现 |

**当前不应用任何 diff 也不会影响已有的取钥能力**：实机扫描已成功，且新增测试锁死了现有行为。
如果应用差异 1/2/4，请以"扫描计数不下降、测试全绿"为验收条件
（`candidate_count`、`registration_record_count`、`decoded_payload_count` 都可从
`SqlCipherKeyScanResult`/`fetch` 侧观察）。

## 6. 未能验证 / 边界声明

1. **没有在本任务中直连实机库**：实机结论来自 Lead 的 `.runtime/wsl_project_keyscan.py` 运行记录，
   本次只做了代码对照 + 合成数据验证（符合"不得就地打开线上库、不打印密钥"的硬约束）。
2. **payload 长度分布未实测**：差异 2 的 4096 vs 8192 谁更贴近真实，没有测量数据；
   两个数字都只是 sanity 上限。
3. **注册记录的字段语义来自 toolkit 的可用实现**，没有对 WCDB 做符号级/反汇编验证；
   本次只能证明"项目实现与 toolkit 实现一致"，不能证明"这个偏移是 WCDB 的官方布局"。
4. **短读假设未实测**（差异 4）：Windows 上的合成 `/proc/<pid>/mem` 按映射边界返回短读，
   但真实 4.1.13.9 进程里 payload 是否真的跨过映射末尾，没有观测。
5. **扫描可见性依赖权限**：实机取钥需要 `CAP_SYS_PTRACE`（toolkit 记录 `ptrace_scope=1` 下
   普通 Python 会 `PermissionError`），本审计不涉及权限路径的验证。
6. 测试环境：Windows + 无 root + 无 WeChat + 无 sqlcipher3；`wechat_ai_bot` 包整体不可导入，
   测试通过**按文件路径加载** `lib/wechat-ai/.../linux_sqlcipher.py` 来拿到生产判据（见测试模块 docstring），
   因此"上游包可正常导入"的路径未在 CI 中覆盖。
