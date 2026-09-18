# 微信升级后如何重新定位

微信升级后 RVA / 序言字节一定变化。agent 会**拒绝 attach** 并输出
`identity-check-failed` 或 `prologue-mismatch`（不会崩溃），此时按本文重新定位。

```bash
BIN=/opt/wechat/wechat
python3 tools/wx_analyze.py info --binary $BIN          # 记录 buildId / sha256
```

## 1. 定位"接收侧"类（`micromsg.AddMsg`）

`AddMsg` 的名字只有 15 字符，编译器用 `movabs` 立即数把类型名**内联**写进
`std::string`（`.rodata` 里根本没有这个字符串），所以要先解码立即数：

```bash
python3 tools/locate/find_tname_fn.py $BIN --find micromsg.AddMsg
#   -> name=micromsg.AddMsg func=0x7dd6640     ← 这就是 GetTypeName()
python3 tools/locate/find_vtable.py $BIN --at 0x<GetTypeName>
#   -> vtable @ 0x... ; [2]=GetTypeName [8]=MergePartialFromCodedStream
```

取 vtable 槽位：

| 槽 | 含义 |
| --- | --- |
| 2 | `GetTypeName` |
| 8 | `MergePartialFromCodedStream` ← **接收侧 hook 点** |
| 9 | `ByteSizeLong` |
| 10 | `SerializeWithCachedSizes` |

`vptr = vtable + 16`（Itanium ABI，`[vptr-8]` 是 typeinfo）。

## 2. 定位"发送侧"类（`micromsg.MicroMsgRequestNew`）

名字超过 22 字符，编译器改为**堆分配 + `movups` 从 `.rodata` 拷字面量**。
注意常见工具只扫 `lea`/`mov`，**扫不到 `movups`**，必须用全覆盖扫描：

```bash
python3 tools/locate/bytefind.py $BIN micromsg.MicroMsgRequestNew   # -> vaddr
python3 tools/locate/ripany.py  $BIN 0x<上一步 vaddr>               # -> owner 函数
python3 tools/locate/find_vtable.py $BIN --at 0x<owner>              # -> vtable
```

规则：**类型名 ≤22 字符 → 解 `movabs`；>22 字符 → `bytefind` + `ripany`。**

## 3. 取序言字节（务必先校验是真实函数入口）

```bash
python3 tools/functions.py $BIN --check 0x<parser>,0x<bytesize>,0x<serialize>
#   三者都必须 real_entry=True —— 把 Interceptor 挂在非入口地址会让微信崩栈

objdump -d --start-address=0x<RVA> --stop-address=0x<RVA+0x20> $BIN
#   前 12~22 字节即 prologue
```

## 4. 重抽字段偏移

**接收侧**：反汇编 `MergePartialFromCodedStream`，每个 `switch(tag)` 分支后的
`[r15+0xNN]` 访问即字段偏移（`r15 = this`），has-bits 在 `+0x6c/+0x6d`。

**发送侧**：反汇编 `SerializeWithCachedSizes`（slot 10）。函数体是

```asm
mov  0x34(%rdi),%eax        ; has_bits 所在偏移
test $0x1,%al               ; bit 1<<(fieldNum-1)
jne  ...
mov  0xNN(%rdi),%rsi        ; 该字段的偏移
mov  $0x1,%edi              ; 字段号
call <WriteString/WriteUInt32/WriteMessage>
```

逐条读即可得到 **has_bits 位 ↔ 字段号 ↔ 偏移** 的完整映射。

## 5. 写进配置

在 `config/versions.json` 里**新增一个版本块**（不要改旧的），把新 RVA、序言、
字段偏移、vtable 填进去，并把 `defaultVersion` 指向它：

```jsonc
"4.1.14.0": {
  "module": "wechat", "buildId": "...", "sha256": "...",
  "addmsg":   { "parserRva": "0x...", "vtableRva": "0x...", "getTypeNameRva": "0x...", "prologue": "...", "fields": { ... } },
  "outgoing": { "vtableRva": "0x...", "hooks": [ ... ], "fields": { ... } }
}
```

## 6. 回归

```bash
bash check.sh                                     # 期望全 PASS
python3 tools/verify_agent.py --process wechat --rpc-status --expect-identity
```

确认 `verification` 为 `prologue-ok`；若为 `already-instrumented`，先停止旧 receiver，切勿叠加 Hook。随后确认
`identity.ok` 与 `outgoingIdentity.ok` 均为 `true`，再实测一条收消息 + 一条发消息。
