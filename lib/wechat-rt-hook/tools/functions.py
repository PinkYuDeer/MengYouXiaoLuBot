#!/usr/bin/env python3
"""Precise function-entry table from the ELF .eh_frame_hdr binary search table.

Why: `tools/wx_analyze.py`'s `find_function_starts()` uses a heuristic (endbr64 + direct call
targets), which produced at least one address that was NOT a real function entry -- hooking it
crashed WeChat with a zero stack pointer. `.eh_frame_hdr` lists every FDE initial location, i.e.
the real entry point of every function that can throw / unwind, so it is the correct source for
"where is it safe to Interceptor.attach?".

Usage
-----
  python3 tools/functions.py <binary> --count
  python3 tools/functions.py <binary> --contains 0x9363c68      # owning function start
  python3 tools/functions.py <binary> --list 0x9360000 0x9368000
  python3 tools/functions.py <binary> --check 0x9364bf6,0x44fca40
"""
from __future__ import annotations

import argparse
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from wx_analyze import Elf, find_function_starts  # noqa: E402

# DWARF exception-header pointer encodings
ABS = 0x00
ULEB = 0x01
UDATA2, UDATA4, UDATA8 = 0x02, 0x03, 0x04
SDATA2, SDATA4, SDATA8 = 0x0A, 0x0B, 0x0C
PCREL = 0x10
DATAREL = 0x30
OMIT = 0xFF


def _read_encoded(data: bytes, off: int, enc: int, base: int) -> tuple[int, int]:
    """Return (value, new_offset). `base` is the address the value is relative to."""
    fmt = enc & 0x0F
    app = enc & 0x70
    if fmt == ABS:
        raw, size = struct.unpack_from("<Q", data, off)[0], 8
    elif fmt == ULEB:
        raw, size, shift = 0, 0, 0
        while True:
            b = data[off + size]
            size += 1
            raw |= (b & 0x7F) << shift
            if not b & 0x80:
                break
            shift += 7
    elif fmt == UDATA2:
        raw, size = struct.unpack_from("<H", data, off)[0], 2
    elif fmt == UDATA4:
        raw, size = struct.unpack_from("<I", data, off)[0], 4
    elif fmt == UDATA8:
        raw, size = struct.unpack_from("<Q", data, off)[0], 8
    elif fmt == SDATA2:
        raw, size = struct.unpack_from("<h", data, off)[0], 2
    elif fmt == SDATA4:
        raw, size = struct.unpack_from("<i", data, off)[0], 4
    elif fmt == SDATA8:
        raw, size = struct.unpack_from("<q", data, off)[0], 8
    else:
        raise ValueError("unsupported encoding %#x" % enc)
    if app == PCREL:
        raw += base + off
    elif app == DATAREL:
        raw += base
    return raw, off + size


def load_functions(elf: Elf) -> list[int]:
    sec = elf.by_name.get(".eh_frame_hdr")
    if sec is None:
        return []
    blob = elf.read(sec.sh_offset, sec.sh_size)
    version, eh_frame_enc, count_enc, table_enc = blob[0], blob[1], blob[2], blob[3]
    if version != 1:
        return []
    base = sec.sh_addr
    _, off = _read_encoded(blob, 4, eh_frame_enc, base)
    count, off = _read_encoded(blob, off, count_enc, base)
    starts = []
    for _ in range(int(count)):
        loc, off = _read_encoded(blob, off, table_enc, base)
        _fde, off = _read_encoded(blob, off, table_enc, base)
        starts.append(loc)
    return sorted(set(starts))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("binary")
    ap.add_argument("--count", action="store_true")
    ap.add_argument("--contains", type=lambda x: int(x, 0))
    ap.add_argument("--list", nargs=2, type=lambda x: int(x, 0), metavar=("LO", "HI"))
    ap.add_argument("--check", default="")
    args = ap.parse_args()

    elf = Elf(args.binary)
    fns = load_functions(elf)
    if not fns:
        print("no .eh_frame_hdr entries")
        return 1
    print(f"# {len(fns)} precise function entries (from .eh_frame_hdr)")

    if args.count:
        return 0

    if args.contains is not None:
        import bisect
        i = bisect.bisect_right(fns, args.contains) - 1
        start = fns[i] if i >= 0 else None
        print(f"query {args.contains:#x} -> function start {start:#x}" if start else "not found")

    if args.list:
        lo, hi = args.list
        for a in fns:
            if lo <= a < hi:
                print(f"  {a:#012x}")

    if args.check:
        proper = set(fns)
        heuristic = set(find_function_starts(elf))
        for token in args.check.split(","):
            a = int(token, 16)
            real = a in proper
            heur = a in heuristic
            import bisect
            i = bisect.bisect_right(fns, a) - 1
            owner = fns[i] if i >= 0 else None
            print(f"  {a:#012x}  real_entry={real}  heuristic_entry={heur}  owning_function={owner:#x}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
