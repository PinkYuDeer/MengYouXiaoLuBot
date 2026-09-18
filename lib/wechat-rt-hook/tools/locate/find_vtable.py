#!/usr/bin/env python3
"""Locate a protobuf/C++ class vtable by its GetTypeName string literal.

Pipeline:
  1. find the exact NUL-terminated literal  (e.g. "micromsg.MicroMsgRequestNew")
  2. find `lea reg, [rip+disp]` sites referencing it  -> GetTypeName()
  3. find the qword in .data.rel.ro holding GetTypeName at vtable slot 2
     (slots 0/1 are the two destructors; slot 2 is GetTypeName for libprotobuf
     MessageLite classes) -> vtable start = hit - 16
  4. print every slot with its RVA plus the precise owning function entry from
     .eh_frame_hdr, so it is safe to feed directly to Interceptor.attach.

Usage:
  find_vtable.py <binary> --name micromsg.MicroMsgRequestNew
  find_vtable.py <binary> --at 0xA9731A8
"""
from __future__ import annotations

import argparse
import bisect
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from wx_analyze import Elf, Relocs, find_rip_refs  # noqa: E402
from functions import load_functions  # noqa: E402


def find_string_addr(elf: Elf, needle: bytes) -> int | None:
    """Addresses of the literal, NUL-terminated or varint-length-prefixed.

    protobuf descriptors store type names length-prefixed inside a serialized
    FileDescriptorProto, so requiring a trailing NUL misses them.
    """
    hits = []
    off = 0
    while True:
        i = elf.data.find(needle, off)
        if i < 0:
            break
        hits.append(i)
        off = i + 1
        if len(hits) > 64:
            break
    addrs = []
    for i in hits:
        a = elf.off_to_addr(i)
        if a is not None:
            addrs.append(a)
    return addrs


def owner_of(fns: list[int], addr: int) -> int | None:
    i = bisect.bisect_right(fns, addr) - 1
    return fns[i] if i >= 0 else None


def scan_vtable_ptr(elf: Elf, rel: Relocs, target: int) -> list[int]:
    """All addresses in a data section whose qword resolves to `target`."""
    out = []
    for sec in elf.sections:
        if sec.name not in (".data.rel.ro", ".data"):
            continue
        base = sec.sh_addr
        blob = elf.read(sec.sh_offset, sec.sh_size)
        for i in range(0, len(blob) - 8, 8):
            v = struct.unpack_from("<Q", blob, i)[0]
            if v == 0:
                r = rel.resolve(base + i)
                if r is not None:
                    v = r
            if v == target:
                out.append(base + i)
    return out


def dump_slots(elf: Elf, rel: Relocs, fns: list[int], vt: int, limit: int = 48) -> None:
    text = elf.text()
    print(f"vtable @ {vt:#x}")
    for idx in range(limit):
        a = vt + 8 * idx
        o = elf.addr_to_off(a)
        if o is None:
            break
        v = struct.unpack_from("<Q", elf.data, o)[0]
        if v == 0:
            r = rel.resolve(a)
            if r is not None:
                v = r
        sec = elf.section_of_addr(v) if v else None
        if sec is None or not sec.exec:
            print(f"  [{idx:>2}] {a:#x} -> {v:#x}  (not exec, end)")
            break
        own = owner_of(fns, v)
        exact = "ENTRY" if own == v else f"in {own:#x}"
        head = elf.read(elf.addr_to_off(v), 16).hex(" ")
        print(f"  [{idx:>2}] {a:#x} -> {v:#x}  {exact:<18} {head}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("binary")
    ap.add_argument("--name")
    ap.add_argument("--at", type=lambda x: int(x, 0))
    ap.add_argument("--ptr", type=lambda x: int(x, 0))
    ap.add_argument("--limit", type=int, default=48)
    args = ap.parse_args()

    elf = Elf(args.binary)
    rel = Relocs(elf)
    fns = load_functions(elf)
    print(f"# {len(fns)} precise function entries")

    if args.ptr is not None:
        hits = scan_vtable_ptr(elf, rel, args.ptr)
        print(f"# data qwords == {args.ptr:#x}: {[hex(h) for h in hits]}")
        for h in hits:
            # h may be a typeinfo.name field (typeinfo layout: {vptr, name})
            ti = h - 8
            vt_hits = scan_vtable_ptr(elf, rel, ti)
            print(f"#   if {h:#x} is typeinfo.name, typeinfo@{ti:#x} referenced by {[hex(v) for v in vt_hits]}")
            for v in vt_hits:
                dump_slots(elf, rel, fns, v + 8, args.limit)
        return 0

    bases = []
    if args.name:
        needle = args.name.encode()
        lit_addrs = find_string_addr(elf, needle)
        print(f"# literal {args.name!r} at {[hex(a) for a in lit_addrs]}")
        if not lit_addrs:
            return 1
        for lit in lit_addrs:
            refs = find_rip_refs(elf, {lit})
            sites = sorted(refs.get(lit, []))
            if sites:
                print(f"#   literal {lit:#x}: {len(sites)} rip refs")
            for s in sites:
                own = owner_of(fns, s)
                print(f"#     ref@{s:#x} in func {own:#x}")
                if own is not None:
                    bases.append(own)
        bases = sorted(set(bases))
    if args.at:
        bases = [args.at]

    for fn in bases:
        hits = scan_vtable_ptr(elf, rel, fn)
        print(f"# function {fn:#x} referenced by {len(hits)} data qwords: {[hex(h) for h in hits]}")
        for h in hits:
            dump_slots(elf, rel, fns, h - 16, args.limit)
    return 0


if __name__ == "__main__":
    sys.exit(main())
