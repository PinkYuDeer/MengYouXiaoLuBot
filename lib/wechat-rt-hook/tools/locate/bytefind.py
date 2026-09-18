#!/usr/bin/env python3
"""Raw byte search in a file, printing file offsets and ELF vaddrs."""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from wx_analyze import Elf  # noqa: E402


def main() -> int:
    path = sys.argv[1]
    elf = Elf(path)
    for needle in sys.argv[2:]:
        b = needle.encode()
        offs = []
        i = 0
        while True:
            j = elf.data.find(b, i)
            if j < 0:
                break
            offs.append(j)
            i = j + 1
            if len(offs) >= 40:
                break
        print(f"{needle!r}: {len(offs)} hits")
        for o in offs[:20]:
            a = elf.off_to_addr(o)
            try:
                end = elf.data.index(b"\x00", o, o + 200)
                ctx = elf.data[o:end].decode("latin-1")
            except ValueError:
                ctx = "<no NUL in 200B>"
            sec = None
            for s in elf.sections:
                if s.sh_offset <= o < s.sh_offset + s.sh_size:
                    sec = s.name
                    break
            print(f"   off={o:#x} vaddr={a if a is None else hex(a)} sec={sec} ctx={ctx[:80]!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
