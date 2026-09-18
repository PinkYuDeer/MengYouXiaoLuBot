#!/usr/bin/env python3
"""Brute-force every RIP-relative reference in .text to a set of target vaddrs.

The pattern table in wx_analyze.find_rip_refs only covers `lea`/`mov` with a
REX.W prefix, which misses `movups xmm,[rip+disp]` (F3 0F 6F /../ etc.) and any
REX.B/REX.R variant. A rip-relative disp32 is always the last 4 bytes of the
instruction, so scanning every offset p with `target = base + p + 4 + disp32`
catches every encoding.

Usage: ripany.py <binary> <target> [target ...]
"""
from __future__ import annotations

import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from wx_analyze import Elf  # noqa: E402
from functions import load_functions  # noqa: E402
import bisect  # noqa: E402


def main() -> int:
    elf = Elf(sys.argv[1])
    fns = load_functions(elf)
    targets = {int(t, 0) for t in sys.argv[2:]}
    text = elf.text()
    blob = elf.read(text.sh_offset, text.sh_size)
    base = text.sh_addr
    n = len(blob)
    try:
        import numpy as np  # type: ignore

        arr = np.frombuffer(blob[: n - (n % 4)], dtype="<i4").astype(np.int64)
        pos = np.arange(len(arr), dtype=np.int64) * 4
        for t in sorted(targets):
            rhs = t - base - 4 - pos
            want = arr - rhs
            hits = pos[want == 0]
            print(f"target {t:#x}: {len(hits)} rip disp32 sites")
            for p in hits[:20]:
                s = base + int(p)
                own = fns[bisect.bisect_right(fns, s) - 1] if fns else None
                print(f"   disp@{s:#x} owner={own if own is None else hex(own)}")
    except ImportError:
        print("# numpy unavailable, slow path")
        for p in range(0, n - 4):
            v = struct.unpack_from("<i", blob, p)[0]
            t = base + p + 4 + v
            if t in targets:
                s = base + p
                own = fns[bisect.bisect_right(fns, s) - 1] if fns else None
                print(f"   target {t:#x} disp@{s:#x} owner={own if own is None else hex(own)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
