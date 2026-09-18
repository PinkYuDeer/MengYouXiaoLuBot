#!/usr/bin/env python3
"""Dump qwords at a vaddr range with R_X86_64_RELATIVE resolution.

Usage: dumpq.py <binary> <vaddr> [count]
"""
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from wx_analyze import Elf, Relocs  # noqa: E402


def main() -> int:
    elf = Elf(sys.argv[1])
    rel = Relocs(elf)
    start = int(sys.argv[2], 0)
    count = int(sys.argv[3], 0) if len(sys.argv) > 3 else 16
    for k in range(count):
        a = start + 8 * k
        o = elf.addr_to_off(a)
        if o is None:
            print(f"  # {a:#x} -> unmapped")
            continue
        v = struct.unpack_from("<Q", elf.data, o)[0]
        note = ""
        if v == 0:
            r = rel.resolve(a)
            if r is not None:
                v = r
                note = " (reloc)"
        sec = elf.section_of_addr(v) if v else None
        where = f"{sec.name}{' exec' if sec and sec.exec else ''}" if sec else "-"
        sval = ""
        if v:
            so = elf.addr_to_off(v)
            if so is not None:
                blob = elf.data[so : so + 96]
                if blob and all(32 <= c < 127 for c in blob.split(b"\x00")[0][:8]) and b"\x00" in blob:
                    sval = blob.split(b"\x00")[0].decode("latin-1")
        print(f"  [{k:>2}] {a:#x} = {v:#x} {note} {where} {('str=' + sval) if sval else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
