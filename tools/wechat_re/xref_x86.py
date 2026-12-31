"""x86_64 版 xref.py:谁引用了某个地址(字符串、vtable、全局对象),不依赖 Ghidra/Hopper。

x86_64 PIE 取地址最常见是一条 `lea reg, [rip+disp32]`(48/4C 8D ... 25 字节序)。
GOT 间接(读某槽指针)常见是 `mov reg, [rip+disp32]`(48/4C 8B ...)。
本脚本用 capstone 线性反汇编 .text,把每条指令的 rip 相对操作数算成绝对地址,和目标比对。

用法:
  python3 xref_x86.py 0xfdeec6                # 谁引用了这个地址(lea,默认)
  python3 xref_x86.py --mov 0x80df308         # 谁从这个地址 mov 读指针(GOT 槽/全局变量)
  python3 xref_x86.py --call 0x4973de8        # 谁 call/jmp 了这个地址
"""
import capstone

import elfmap


def _decode(elf):
    md = capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_64)
    md.detail = True
    return md.disasm(elf.text(), elf.text_va)


def scan(elf, targets, mode="lea"):
    """mode: lea(取地址) / mov(rip 相对读写,含 lea) / call(直接 call/jmp 到绝对地址)。"""
    targets = set(targets)
    hits = []
    for insn in _decode(elf):
        if mode in ("lea", "mov"):
            if mode == "lea" and insn.mnemonic != "lea":
                continue
            if mode == "mov" and insn.mnemonic not in ("lea", "mov", "movzx", "movsxd", "cmp"):
                continue
            for op in insn.operands:
                if op.type == capstone.x86.X86_OP_MEM and op.mem.base == capstone.x86.X86_REG_RIP:
                    target = insn.address + insn.size + op.mem.disp
                    if target in targets:
                        hits.append((target, insn.address))
        elif mode == "call":
            if insn.mnemonic not in ("call", "jmp"):
                continue
            if insn.operands and insn.operands[0].type == capstone.x86.X86_OP_IMM:
                target = insn.operands[0].imm
                if target in targets:
                    hits.append((target, insn.address))
    return hits


def main():
    ap = elfmap.parser(__doc__)
    ap.add_argument("--mov", action="store_true", help="匹配任意 rip 相对 mov/lea/cmp(读指针/比较)")
    ap.add_argument("--call", action="store_true", help="匹配直接 call/jmp 绝对地址")
    ap.add_argument("addr", nargs="+", type=elfmap.hexint)
    a = ap.parse_args()
    elf = elfmap.Elf(a.bin)
    mode = "call" if a.call else ("mov" if a.mov else "lea")
    for t, at in scan(elf, a.addr, mode):
        print(f"0x{t:x} 被引用于 0x{at:x}")


if __name__ == "__main__":
    main()
