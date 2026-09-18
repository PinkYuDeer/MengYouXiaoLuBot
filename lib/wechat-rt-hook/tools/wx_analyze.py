#!/usr/bin/env python3
"""Static analysis helper for the Linux WeChat binary (4.1.13.9).

Subcommands
-----------
  info        --binary B                      : ELF layout summary
  strings     --binary B --pattern P [-n N]   : find ASCII strings and their vaddrs
  xref        --binary B --pattern P          : find RIP-relative code refs to a string
  disasm      --binary B --vaddr V [--len L]  : disassemble at a virtual address
  func        --binary B --vaddr V [--len L]  : function-start estimate + disasm
  protodesc   --binary B [--pattern micromsg.AddMsg] : extract FieldDescriptorProto data

All addresses are virtual addresses (PIE-relative, i.e. as seen in the file).
"""

from __future__ import annotations

import argparse
import re
import struct
import sys
from dataclasses import dataclass


# --------------------------------------------------------------------------- ELF
@dataclass
class Section:
    name: str
    sh_addr: int
    sh_offset: int
    sh_size: int
    sh_flags: int
    sh_type: int

    @property
    def addr_end(self) -> int:
        return self.sh_addr + self.sh_size

    @property
    def exec(self) -> bool:
        return bool(self.sh_flags & 0x4)


class Elf:
    def __init__(self, path: str):
        self.path = path
        self.data = open(path, "rb").read()
        self.sections: list[Section] = []
        self._parse()

    def _parse(self) -> None:
        d = self.data
        assert d[:4] == b"\x7fELF" and d[4] == 2, "expected ELF64"
        e_shoff, = struct.unpack_from("<Q", d, 0x28)
        e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", d, 0x3A)
        raw = []
        for i in range(e_shnum):
            off = e_shoff + i * e_shentsize
            name, typ, flags, addr, offset, size = struct.unpack_from("<IIQQQQ", d, off)
            raw.append((name, typ, flags, addr, offset, size, off))
        strtab_off = raw[e_shstrndx][4]
        for name, typ, flags, addr, offset, size, _ in raw:
            end = d.index(b"\x00", strtab_off + name)
            sname = d[strtab_off + name : end].decode("latin-1")
            self.sections.append(Section(sname, addr, offset, size, flags, typ))
        self.by_name = {s.name: s for s in self.sections}

    def read(self, offset: int, size: int) -> bytes:
        return self.data[offset : offset + size]

    def section_of_addr(self, addr: int) -> Section | None:
        for s in self.sections:
            if s.sh_addr <= addr < s.addr_end and s.sh_type != 8:  # skip NOBITS
                return s
        return None

    def addr_to_off(self, addr: int) -> int | None:
        s = self.section_of_addr(addr)
        if s is None:
            return None
        return s.sh_offset + (addr - s.sh_addr)

    def off_to_addr(self, off: int) -> int | None:
        for s in self.sections:
            if s.sh_type != 8 and s.sh_offset <= off < s.sh_offset + s.sh_size:
                return s.sh_addr + (off - s.sh_offset)
        return None

    def text(self) -> Section:
        return self.by_name[".text"]

    def rodata(self) -> Section:
        return self.by_name[".rodata"]


# ----------------------------------------------------------------- protobuf wire
def pb_read_varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = 0
    val = 0
    while True:
        b = buf[i]
        i += 1
        val |= (b & 0x7F) << shift
        if not b & 0x80:
            return val, i
        shift += 7


def pb_iter(buf: bytes, start: int = 0, end: int | None = None):
    """Yield (field_number, wire_type, value_bytes_or_int, next_index)."""
    if end is None:
        end = len(buf)
    i = start
    while i < end:
        try:
            key, i = pb_read_varint(buf, i)
        except IndexError:
            return
        fn, wt = key >> 3, key & 7
        if fn == 0:
            return
        if wt == 0:
            try:
                v, i = pb_read_varint(buf, i)
            except IndexError:
                return
            yield fn, wt, v, i
        elif wt == 2:
            try:
                ln, i = pb_read_varint(buf, i)
            except IndexError:
                return
            if i + ln > end:
                return
            yield fn, wt, buf[i : i + ln], i + ln
            i += ln
        elif wt == 5:
            v = struct.unpack_from("<f", buf, i)[0] if False else struct.unpack_from("<I", buf, i)[0]
            i += 4
            yield fn, wt, v, i
        elif wt == 1:
            v = struct.unpack_from("<Q", buf, i)[0]
            i += 8
            yield fn, wt, v, i
        else:
            return


# ---------------------------------------------------------------------- helpers
RIP_LEA = re.compile(b"[\x48\x4c]\x8d[\x05\x0d\x15\x1d\x2d\x35\x3d]")
RIP_MOV = re.compile(b"[\x48\x4c]\x8b[\x05\x0d\x15\x1d\x2d\x35\x3d]")
ENDBR64 = b"\xf3\x0f\x1e\xfa"


def find_rip_refs(elf: Elf, targets: set[int], include_mov: bool = True):
    """Return dict target_addr -> sorted list of instruction vaddrs referencing it."""
    text = elf.text()
    blob = elf.read(text.sh_offset, text.sh_size)
    base = text.sh_addr
    hits: dict[int, list[int]] = {}
    pats = [RIP_LEA] + ([RIP_MOV] if include_mov else [])
    for pat in pats:
        for m in pat.finditer(blob):
            i = m.start()
            disp = struct.unpack_from("<i", blob, i + 3)[0]
            tgt = base + i + 7 + disp
            if tgt in targets:
                hits.setdefault(tgt, []).append(base + i)
            # tolerate refs into the middle of a string (e.g. format-arg splitting)
            for delta in (1, 2):
                if tgt - delta in targets:
                    hits.setdefault(tgt - delta, []).append(base + i + delta * 0)
                    break
    return hits


def find_function_starts(elf: Elf, window: int = 0x2000):
    """Approximate function starts: endbr64 sites plus direct call targets."""
    text = elf.text()
    blob = elf.read(text.sh_offset, text.sh_size)
    base = text.sh_addr
    starts = set()
    for m in re.finditer(re.escape(ENDBR64), blob):
        starts.add(base + m.start())
    # E8 rel32 call targets
    for m in re.finditer(b"\xe8", blob):
        i = m.start()
        if i + 5 > len(blob):
            continue
        rel = struct.unpack_from("<i", blob, i + 1)[0]
        tgt = base + i + 5 + rel
        if text.sh_addr <= tgt < text.addr_end:
            starts.add(tgt)
    return sorted(starts)


def containing_function(starts: list[int], addr: int) -> int | None:
    import bisect

    i = bisect.bisect_right(starts, addr) - 1
    return starts[i] if i >= 0 else None


class Relocs:
    """Parse .rela.dyn / .rela.plt into {r_offset: (type, addend)}."""

    def __init__(self, elf: Elf):
        self.map: dict[int, tuple[int, int]] = {}
        d = elf.data
        for s in elf.sections:
            if s.sh_type != 4:  # SHT_RELA
                continue
            for i in range(0, s.sh_size, 24):
                off = s.sh_offset + i
                r_offset, r_info, r_addend = struct.unpack_from("<QQq", d, off)
                self.map[r_offset] = (r_info & 0xFFFFFFFF, r_addend)

    def resolve(self, addr: int) -> int | None:
        e = self.map.get(addr)
        if e is None:
            return None
        return e[1]


def ptrscan(elf: Elf, target: int, relocs: Relocs | None = None):
    """Find every location holding a pointer equal to `target` (raw or via RELA)."""
    needle = struct.pack("<Q", target)
    hits = []
    start = 0
    while True:
        i = elf.data.find(needle, start)
        if i < 0:
            break
        start = i + 1
        v = elf.off_to_addr(i)
        hits.append((i, v))
    if relocs is None:
        relocs = Relocs(elf)
    for r_off, (r_type, r_addend) in relocs.map.items():
        if r_addend == target and r_type == 8:  # R_X86_64_RELATIVE
            hits.append((elf.addr_to_off(r_off) if elf.addr_to_off(r_off) is not None else -1, r_off))
    # dedupe by vaddr
    seen = {}
    for off, v in hits:
        if v is None:
            continue
        seen[v] = off
    return sorted(seen.items())


def disasm(elf: Elf, vaddr: int, length: int = 200) -> str:
    from capstone import Cs, CS_ARCH_X86, CS_MODE_64

    off = elf.addr_to_off(vaddr)
    if off is None:
        return f"<no section for {vaddr:#x}>"
    code = elf.read(off, length)
    md = Cs(CS_ARCH_X86, CS_MODE_64)
    md.detail = True
    out = []
    for ins in md.disasm(code, vaddr):
        out.append(f"{ins.address:#012x}  {ins.bytes.hex(' '):<24} {ins.mnemonic} {ins.op_str}")
    return "\n".join(out)


# ------------------------------------------------------------------- subcommands
def cmd_info(args):
    elf = Elf(args.binary)
    print(f"file: {elf.path}  size={len(elf.data)}")
    for s in elf.sections:
        if s.sh_size == 0:
            continue
        print(f"  {s.name:<20} addr={s.sh_addr:#012x} off={s.sh_offset:#010x} size={s.sh_size:#010x} "
              f"{'X' if s.exec else ' '}{'W' if s.sh_flags & 1 else ' '}")


def cmd_strings(args):
    elf = Elf(args.binary)
    pat = args.pattern.encode()
    n = 0
    start = 0
    while True:
        i = elf.data.find(pat, start)
        if i < 0:
            break
        start = i + 1
        v = elf.off_to_addr(i)
        if v is None:
            continue
        # expand to printable run
        s = i
        while s > 0 and 32 <= elf.data[s - 1] < 127:
            s -= 1
        e = i
        while e < len(elf.data) and 32 <= elf.data[e] < 127:
            e += 1
        ctx = elf.data[s:e][:200].decode("latin-1")
        print(f"{v:#012x} (off {i:#x})  {ctx!r}")
        n += 1
        if args.limit and n >= args.limit:
            break
    print(f"-- {n} hit(s)")


def cmd_xref(args):
    elf = Elf(args.binary)
    pat = args.pattern.encode()
    targets: dict[int, str] = {}
    start = 0
    while True:
        i = elf.data.find(pat, start)
        if i < 0:
            break
        start = i + 1
        v = elf.off_to_addr(i)
        if v is None:
            continue
        s = i
        while s > 0 and 32 <= elf.data[s - 1] < 127:
            s -= 1
        e = i
        while e < len(elf.data) and 32 <= elf.data[e] < 127:
            e += 1
        targets[v] = elf.data[s:e][:120].decode("latin-1")
    print(f"anchor strings: {len(targets)}")
    hits = find_rip_refs(elf, set(targets), include_mov=args.mov)
    starts = find_function_starts(elf)
    rows = []
    for tgt, refs in hits.items():
        for r in refs:
            fn = containing_function(starts, r)
            rows.append((fn or 0, r, tgt, targets[tgt]))
    rows.sort()
    for fn, r, tgt, s in rows:
        print(f"func~{fn:#012x}  xref@{r:#012x}  str@{tgt:#012x}  {s!r}")
    print(f"-- {len(rows)} xref(s)")


def cmd_disasm(args):
    elf = Elf(args.binary)
    print(disasm(elf, args.vaddr, args.length))


def cmd_ptrscan(args):
    elf = Elf(args.binary)
    rel = Relocs(elf)
    print(f"relocations: {len(rel.map)}")
    for v, off in ptrscan(elf, args.vaddr, rel):
        s = elf.section_of_addr(v)
        extra = ""
        if s is not None:
            extra = f" section={s.name}"
            # dump a small window of surrounding pointers
            if args.window:
                vals = []
                for k in range(-args.window, args.window + 1):
                    a = v + 8 * k
                    o = elf.addr_to_off(a)
                    raw = struct.unpack_from("<Q", elf.data, o)[0] if o is not None else 0
                    if raw == 0:
                        raw = rel.resolve(a) or 0
                    vals.append(f"{'<-- ' if k == 0 else '    '}{a:#012x}: {raw:#x}")
                extra += "\n" + "\n".join(vals)
        print(f"ptr@{v:#012x}{extra}")


def cmd_refs(args):
    """RIP-relative code references to an arbitrary address."""
    elf = Elf(args.binary)
    hits = find_rip_refs(elf, {args.vaddr}, include_mov=args.mov)
    starts = find_function_starts(elf)
    for tgt, refs in hits.items():
        for r in refs:
            fn = containing_function(starts, r)
            print(f"func~{fn:#012x}  xref@{r:#012x}  ->  {tgt:#012x}")
    print(f"-- {sum(len(v) for v in hits.values())} ref(s)")


def cmd_inline(args):
    """Find byte patterns occurring inside .text (inline/inlined string materialisation)."""
    elf = Elf(args.binary)
    text = elf.text()
    pat = args.pattern.encode()
    blob = elf.read(text.sh_offset, text.sh_size)
    starts = find_function_starts(elf)
    n = 0
    for m in re.finditer(re.escape(pat), blob):
        v = text.sh_addr + m.start()
        fn = containing_function(starts, v)
        print(f"inline@{v:#012x} func~{fn:#012x}  ctx={blob[max(0,m.start()-24):m.start()+len(pat)+24]!r}")
        n += 1
        if n >= args.limit:
            break
    print(f"-- {n} inline hit(s)")


def cmd_textdisasm(args):
    elf = Elf(args.binary)
    print(disasm(elf, args.vaddr, args.length))


def cmd_callers(args):
    """Find direct call rel32 sites targeting an address."""
    elf = Elf(args.binary)
    text = elf.text()
    blob = elf.read(text.sh_offset, text.sh_size)
    base = text.sh_addr
    starts = find_function_starts(elf)
    n = 0
    for m in re.finditer(b"\xe8", blob):
        i = m.start()
        if i + 5 > len(blob):
            continue
        rel = struct.unpack_from("<i", blob, i + 1)[0]
        tgt = base + i + 5 + rel
        if tgt == args.vaddr:
            fn = containing_function(starts, base + i)
            print(f"call@{base + i:#012x}  in func~{fn:#012x}")
            n += 1
    print(f"-- {n} direct caller(s)")


def cmd_func(args):
    elf = Elf(args.binary)
    starts = find_function_starts(elf)
    fn = containing_function(starts, args.vaddr)
    print(f"container function start ~ {fn:#x}" if fn else "no function start found")
    if fn:
        print(disasm(elf, fn, args.length))


def cmd_protodesc(args):
    """Locate serialized FileDescriptorProto blobs and dump requested message fields."""
    elf = Elf(args.binary)
    blob_all = elf.data
    # FileDescriptorProto.package is field 2 (tag 0x12); look for 0x12 len "micromsg"
    anchor = b"\x12\x07micromsg"
    offs = []
    start = 0
    while True:
        i = blob_all.find(anchor, start)
        if i < 0:
            break
        start = i + 1
        offs.append(i)
    print(f"'\\x12\\x07micromsg' occurrences: {len(offs)}")
    msgs: dict[str, list[tuple[str, int, int]]] = {}
    for o in offs:
        # The FileDescriptorProto starts right before the package field: field 1 name=micromsg
        cand = o - 9
        if cand < 0 or blob_all[cand : cand + 9] != b"\x0a\x07micromsg":
            cand = o
        # walk forward, trying to parse a FileDescriptorProto
        try:
            fields = list(pb_iter(blob_all, cand, min(len(blob_all), cand + 4096)))
        except Exception:
            continue
        for fn, wt, val, _ in fields:
            if fn == 4 and wt == 2:  # message_type
                mname = None
                mfields = []
                for mf, mwt, mval, _ in pb_iter(val):
                    if mf == 1 and mwt == 2:
                        mname = mval.decode("latin-1", "replace")
                    elif mf == 2 and mwt == 2:  # field
                        fname, fnum, ftype, ftype_name, flabel = None, None, None, None, None
                        for ff, fwt, fval, _ in pb_iter(mval):
                            if ff == 1 and fwt == 2:
                                fname = fval.decode("latin-1", "replace")
                            elif ff == 3 and fwt == 0:
                                fnum = fval
                            elif ff == 5 and fwt == 0:
                                ftype = fval
                            elif ff == 6 and fwt == 2:
                                ftype_name = fval.decode("latin-1", "replace")
                            elif ff == 4 and fwt == 0:
                                flabel = fval
                        if fname:
                            mfields.append((fname, fnum, ftype, ftype_name, flabel))
                if mname and mfields:
                    prev = msgs.get(mname)
                    if prev is None or len(mfields) > len(prev):
                        msgs[mname] = mfields
    print(f"messages recovered: {len(msgs)}")
    targets = [args.pattern] if args.pattern else []
    for name in targets:
        if name in msgs:
            print(f"\n=== {name} ===")
            for fname, fnum, ftype, ftype_name, flabel in sorted(msgs[name], key=lambda x: x[1] or 0):
                print(f"  {fnum:>4}  {fname:<28} type={ftype} type_name={ftype_name} label={flabel}")
        else:
            print(f"\n=== {name} === NOT FOUND")
            near = [k for k in msgs if args.pattern.split('.')[-1].lower() in k.lower()]
            print("  near matches:", near[:20])
    if args.list:
        for k in sorted(msgs):
            print(f"  {k} ({len(msgs[k])} fields)")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = lambda p: p.add_argument("--binary", required=True)

    p = sub.add_parser("info"); b(p); p.set_defaults(func=cmd_info)
    p = sub.add_parser("strings"); b(p); p.add_argument("--pattern", required=True)
    p.add_argument("--limit", type=int, default=200); p.set_defaults(func=cmd_strings)
    p = sub.add_parser("xref"); b(p); p.add_argument("--pattern", required=True)
    p.add_argument("--mov", action="store_true"); p.set_defaults(func=cmd_xref)
    p = sub.add_parser("disasm"); b(p); p.add_argument("--vaddr", type=lambda x: int(x, 0), required=True)
    p.add_argument("--length", type=lambda x: int(x, 0), default=0x100); p.set_defaults(func=cmd_disasm)
    p = sub.add_parser("func"); b(p); p.add_argument("--vaddr", type=lambda x: int(x, 0), required=True)
    p.add_argument("--length", type=lambda x: int(x, 0), default=0x300); p.set_defaults(func=cmd_func)
    p = sub.add_parser("protodesc"); b(p); p.add_argument("--pattern", default="")
    p.add_argument("--list", action="store_true"); p.set_defaults(func=cmd_protodesc)
    p = sub.add_parser("ptrscan"); b(p); p.add_argument("--vaddr", type=lambda x: int(x, 0), required=True)
    p.add_argument("--window", type=int, default=0); p.set_defaults(func=cmd_ptrscan)
    p = sub.add_parser("refs"); b(p); p.add_argument("--vaddr", type=lambda x: int(x, 0), required=True)
    p.add_argument("--mov", action="store_true"); p.set_defaults(func=cmd_refs)
    p = sub.add_parser("inline"); b(p); p.add_argument("--pattern", required=True)
    p.add_argument("--limit", type=int, default=40); p.set_defaults(func=cmd_inline)
    p = sub.add_parser("callers"); b(p); p.add_argument("--vaddr", type=lambda x: int(x, 0), required=True)
    p.set_defaults(func=cmd_callers)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
