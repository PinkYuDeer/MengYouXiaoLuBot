#!/usr/bin/env python3
"""Find a protobuf class's `GetTypeName()` by decoding its inline movabs string build.

WeChat's build inlines the type name with 64-bit `movabs` immediates into a
libc++ SSO std::string (the literal never appears in .rodata), so a byte search
for "micromsg.AddMsg" finds nothing. The emitted code shape is:

    c6 07 <len>              movb $len,(%rdi)
    48 b9 <imm64>            movabs $imm,%rcx     (chunk of the name)
    48 89 4f <disp8>         mov %rcx,<disp>(%rdi)
    ... repeated ...
    c6 47 <disp8> 00         movb $0,<disp>(%rdi)

This decoder reconstructs the exact name per function and can match a target.

Usage:
  find_tname_fn.py <binary> --find micromsg.MicroMsgRequestNew
  find_tname_fn.py <binary> --prefix micromsg --limit 20
"""
from __future__ import annotations

import argparse
import bisect
import os
import re
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from wx_analyze import Elf  # noqa: E402
from functions import load_functions  # noqa: E402

MOVABS = re.compile(rb"[\x48\x49\x4c\x4d][\xb8-\xbf]")


def decode_name_at(blob: bytes, i: int) -> tuple[str, int] | None:
    """Decode the SSO string build starting at `i`. Returns (name, end_offset)."""
    if i + 3 > len(blob) or blob[i] != 0xC6 or blob[i + 1] != 0x07:
        return None
    # libc++ short-string layout: byte0 = size << 1
    ln = blob[i + 2] >> 1
    if ln == 0 or ln > 22:
        return None
    buf = bytearray(ln + 1)
    k = i + 3
    chunks = 0
    while k + 2 <= len(blob) and blob[k] == 0x48 and blob[k + 1] in (0xB8, 0xB9, 0xBA, 0xBB):
        imm = struct.unpack_from("<Q", blob, k + 2)[0]
        k += 10
        if k + 4 <= len(blob) and blob[k] == 0x48 and blob[k + 1] == 0x89 and (blob[k + 2] & 0xC7) == 0x47:
            disp = blob[k + 3]
            k += 4
            raw = struct.pack("<Q", imm)
            for j, b in enumerate(raw):
                if disp + j <= ln:
                    buf[disp + j] = b
            chunks += 1
        else:
            return None
    if chunks == 0:
        return None
    # terminator
    if k + 4 <= len(blob) and blob[k] == 0xC6 and blob[k + 1] == 0x47 and blob[k + 3] == 0x00:
        k += 4
    name = bytes(buf[1 : ln + 1]).decode("latin-1")
    if not all(32 <= ord(c) < 127 for c in name):
        return None
    return name, k


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("binary")
    ap.add_argument("--find")
    ap.add_argument("--prefix", default="micromsg.")
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--around", type=lambda x: int(x, 0))
    args = ap.parse_args()

    elf = Elf(args.binary)
    fns = load_functions(elf)
    text = elf.text()
    blob = elf.read(text.sh_offset, text.sh_size)
    base = text.sh_addr

    results = []  # (name, site_addr, func_entry)
    for m in MOVABS.finditer(blob):
        i = m.start()
        if i + 10 > len(blob):
            continue
        imm = struct.unpack_from("<Q", blob, i + 2)[0]
        raw = struct.pack("<Q", imm)
        if not (b"microm" in raw or b"roMsg" in raw or b"Msg" in raw or raw[:1].isalpha()):
            continue
        # the movabs stores into (%rdi)+disp; find the start of the string build
        for back in range(1, 40):
            j = i - back
            if j < 0:
                break
            if blob[j] == 0xC6 and blob[j + 1] == 0x07:
                dec = decode_name_at(blob, j)
                if dec and j + (dec[1] - j) > i:
                    name, end = dec
                    f = base + j
                    idx = bisect.bisect_right(fns, f) - 1
                    owner = fns[idx] if idx >= 0 else None
                    results.append((name, f, owner, owner == f))
                    break

    seen = set()
    uniq = []
    for name, site, owner, exact in results:
        key = (name, owner)
        if key in seen:
            continue
        seen.add(key)
        uniq.append((name, site, owner, exact))

    print(f"# {len(uniq)} distinct inline type-name builders")
    if args.find:
        hit = [u for u in uniq if u[0] == args.find]
        print(f"# matches for {args.find!r}: {len(hit)}")
        for name, site, owner, exact in hit:
            print(f"  name={name} site={site:#x} func={owner if owner is None else hex(owner)} real_entry={exact}")
        return 0
    if args.around is not None:
        hit = [u for u in uniq if u[2] is not None and abs(u[2] - args.around) < 0x400]
        for name, site, owner, exact in hit:
            print(f"  name={name} site={site:#x} func={owner if owner is None else hex(owner)} real_entry={exact}")
        return 0
    n = 0
    for name, site, owner, exact in uniq:
        if name.startswith(args.prefix):
            print(f"  {name}  func={owner if owner is None else hex(owner)} real_entry={exact}")
            n += 1
            if n >= args.limit:
                break
    return 0


if __name__ == "__main__":
    sys.exit(main())
