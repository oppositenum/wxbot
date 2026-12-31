"""对 x86_64 微信二进制整段 .text 线性反汇编一次,建好全部索引,后续查询 O(1)。

比逐次重新反汇编(xref_x86.py 单独跑一次要 ~90s)快得多。索引存 pickle,换目标/重跑都不用等。

用法:
  python3 index_x86.py --bin /tmp/x93/wechat --out /tmp/x93/idx.pkl     # 建索引(~90s~几分钟)
  python3 index_x86.py --out /tmp/x93/idx.pkl --query 0xfdeec6          # 查谁引用了这个地址(rip 相对)
  python3 index_x86.py --out /tmp/x93/idx.pkl --calls 0x4973de8         # 查谁 call/jmp 了这个地址
  python3 index_x86.py --out /tmp/x93/idx.pkl --funcstart 0x39dee7c     # 这条指令所在函数入口(endbr64 回溯)
"""
import pickle
import sys
import time

import capstone
import elfmap

X86_OP_MEM = capstone.x86.X86_OP_MEM
X86_OP_IMM = capstone.x86.X86_OP_IMM
X86_REG_RIP = capstone.x86.X86_REG_RIP


def build(path):
    elf = elfmap.Elf(path)
    md = capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_64)
    md.detail = True
    rip_refs = {}   # target -> [(insn_addr, mnemonic)]
    calls = {}      # target -> [insn_addr]
    func_starts = []  # endbr64 地址,近似函数入口(CET 下几乎每个可间接调用的函数都有)
    t0 = time.time()
    n = 0
    text = elf.text()
    va0 = elf.text_va
    for insn in md.disasm(text, va0):
        n += 1
        if insn.mnemonic == "endbr64":
            func_starts.append(insn.address)
            continue
        if insn.mnemonic in ("call", "jmp") and insn.operands:
            op = insn.operands[0]
            if op.type == X86_OP_IMM:
                calls.setdefault(op.imm, []).append(insn.address)
            continue
        for op in insn.operands:
            if op.type == X86_OP_MEM and op.mem.base == X86_REG_RIP:
                target = insn.address + insn.size + op.mem.disp
                rip_refs.setdefault(target, []).append((insn.address, insn.mnemonic))
    dt = time.time() - t0
    print(f"反汇编 {n} 条指令,{dt:.1f}s;rip 引用 {len(rip_refs)} 个目标,call/jmp {len(calls)} 个目标,"
          f"endbr64(近似函数入口) {len(func_starts)} 个", file=sys.stderr)
    return dict(rip_refs=rip_refs, calls=calls, func_starts=sorted(func_starts),
                text_va=va0, text_size=elf.text_size, path=path)


def funcstart(idx, addr):
    import bisect
    fs = idx["func_starts"]
    i = bisect.bisect_right(fs, addr) - 1
    return fs[i] if i >= 0 else None


def main():
    ap = elfmap.parser(__doc__)
    ap.add_argument("--out", required=True)
    ap.add_argument("--query", type=elfmap.hexint, action="append", default=[])
    ap.add_argument("--calls", type=elfmap.hexint, action="append", default=[])
    ap.add_argument("--funcstart", type=elfmap.hexint, action="append", default=[])
    a = ap.parse_args()
    import os
    if a.query or a.calls or a.funcstart:
        with open(a.out, "rb") as f:
            idx = pickle.load(f)
    else:
        idx = build(a.bin)
        with open(a.out, "wb") as f:
            pickle.dump(idx, f)
        print(f"索引已存 {a.out}", file=sys.stderr)
        return
    for t in a.query:
        for at, mnem in idx["rip_refs"].get(t, []):
            print(f"0x{t:x} 被 {mnem} 引用于 0x{at:x}")
        if t not in idx["rip_refs"]:
            print(f"0x{t:x}: 没找到 rip 相对引用")
    for t in a.calls:
        for at in idx["calls"].get(t, []):
            print(f"0x{t:x} 被 call/jmp 于 0x{at:x}")
        if t not in idx["calls"]:
            print(f"0x{t:x}: 没找到直接 call/jmp")
    for a_ in a.funcstart:
        s = funcstart(idx, a_)
        print(f"0x{a_:x} -> 函数入口(endbr64) {hex(s) if s else '未找到'}")


if __name__ == "__main__":
    main()
