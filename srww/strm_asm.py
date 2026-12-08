# -*- coding: utf-8 -*-
"""keystone 汇编 / capstone 校验的共用工具（ARM7 与 ARM9 两侧都用）。

keystone 不返回符号表，所以标签地址用「前缀汇编长度」求出：每个标签都紧跟
在一条 .ltorg 之后，截断到标签前一行不会改变前面任何指令或字面池的位置。
"""
import re
import struct

from keystone import Ks, KS_ARCH_ARM, KS_MODE_ARM
from capstone import Cs, CS_ARCH_ARM, CS_MODE_ARM

_LABEL = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):")


def render(src, layout):
    """Substitute layout constants, rejecting any that were left bare.

    keystone silently returns zero instructions for an undefined symbol, so
    a missing brace (`#VOL_MAX` instead of `#{VOL_MAX}`) would otherwise
    assemble to nothing without raising.
    """
    names = {k: getattr(layout, k) for k in dir(layout)
             if k.isupper() and isinstance(getattr(layout, k), int)}
    out = src.format(**names)
    code = "\n".join(line.split("@", 1)[0] for line in out.splitlines())
    bare = sorted(k for k in names if re.search(r"\b%s\b" % k, code))
    if bare:
        raise ValueError("unsubstituted placeholder(s): %s" % ", ".join(bare))
    if not out.isascii():
        raise ValueError("keystone requires ASCII assembly source")
    return out


def assemble(src, base):
    ks = Ks(KS_ARCH_ARM, KS_MODE_ARM)
    enc, count = ks.asm(src, base)
    if enc is None:
        raise ValueError("keystone produced no code (undefined symbol?)")
    return bytes(enc), count


def symbols(src, base):
    """Function-entry label -> runtime address, via prefix-assembly length.

    Only labels preceded by `.ltorg` (or the first label) are reported: a
    prefix cut at a pool boundary assembles to exactly the bytes that precede
    the label in the full image. Cutting mid-function would let keystone
    auto-flush pending literals and inflate the offset.
    """
    lines = src.splitlines(True)
    all_labels = [m.group(1) for m in (_LABEL.match(l) for l in lines) if m]
    out = {}
    prev = ""
    for i, line in enumerate(lines):
        m = _LABEL.match(line)
        if m:
            if not out or prev.strip() == ".ltorg":
                prefix = "".join(lines[:i])
                code = "\n".join(l.split("@", 1)[0] for l in prefix.splitlines())
                if code.strip():
                    # functions forward-reference later functions; bind those
                    # names as bare trailing labels, which emit no bytes
                    defined = {mm.group(1) for mm in
                               (_LABEL.match(l) for l in prefix.splitlines()) if mm}
                    prefix += "".join("\n%s:" % n for n in all_labels
                                      if n not in defined)
                    blob, _ = assemble(prefix, base)
                else:
                    blob = b""
                out[m.group(1)] = base + len(blob)
        if line.strip() and not line.strip().startswith("@"):
            prev = line
    return out


def walk(blob, base):
    """Every word; undecodable words are literal-pool data, not code."""
    md = Cs(CS_ARCH_ARM, CS_MODE_ARM)
    out = []
    for off in range(0, len(blob) - 3, 4):
        a = base + off
        word = blob[off:off + 4]
        got = list(md.disasm(word, a))
        if got:
            out.append((a, got[0].mnemonic, got[0].op_str, True))
        else:
            out.append((a, ".word", "0x%08X" % struct.unpack("<I", word)[0], False))
    return out


def ldrlit(w, addr):
    """(addr of the pool word) for an LDR-literal, else None."""
    if (w & 0x0F7F0000) != 0x051F0000 or (w >> 28) == 0xF:
        return None
    imm = w & 0xFFF
    return addr + 8 + imm if (w & 0x00800000) else addr + 8 - imm


def word_at(blob, base, addr):
    return struct.unpack("<I", blob[addr - base:addr - base + 4])[0]


def verify(blob, base, size_limit, external=(), expected=None,
           armv4=False, verbose=False):
    """Size / alignment / branch targets / literal-pool values.

    external: addresses a B or BL may leave the blob for.
    expected: set of legal pool values (None = skip that check).
    armv4:    reject BLX-register (ARM7TDMI-S has no BLX).
    """
    problems = []
    if len(blob) > size_limit:
        problems.append("code %d bytes exceeds limit %d" % (len(blob), size_limit))
    if len(blob) % 4:
        problems.append("code length not a multiple of 4")

    ext = set(external)
    rows = walk(blob, base)
    # Literal-pool words are data even when they happen to decode as a branch
    # (e.g. a stored BL opcode). Collect every pool address first so the branch
    # checks below skip them instead of raising false "leaves blob" errors.
    pool_targets = set()
    for a, mn, ops, is_code in rows:
        t = ldrlit(word_at(blob, base, a), a)
        if t is not None and base <= t < base + len(blob) and (t - base) % 4 == 0:
            pool_targets.add(t)
    pool_reads = {}
    for a, mn, ops, is_code in rows:
        if not is_code:
            continue
        w = word_at(blob, base, a)
        if a not in pool_targets:
            if armv4 and (w & 0x0FFFFFF0) == 0x012FFF30:
                problems.append("BLX register at %08X: unavailable on ARMv4T" % a)
            if (w & 0x0E000000) == 0x0A000000 and (w >> 28) != 0xF:
                imm = w & 0xFFFFFF
                if imm & 0x800000:
                    imm -= 0x1000000
                dst = a + 8 + imm * 4
                if not (base <= dst < base + len(blob)) and dst not in ext:
                    problems.append("%s at %08X leaves blob -> %08X" % (mn, a, dst))
        t = ldrlit(w, a)
        if t is not None:
            if not (base <= t < base + len(blob) and (t - base) % 4 == 0):
                problems.append("LDR-literal at %08X points outside blob: %08X"
                                % (a, t))
            else:
                val = word_at(blob, base, t)
                pool_reads[a] = (t, val)
                if expected is not None and val not in expected:
                    problems.append("LDR-literal at %08X loads unexpected %08X"
                                    % (a, val))
    # MOVW/MOVT are ARMv6T2+; neither ARM7TDMI nor ARM926EJ-S decodes them.
    # keystone silently picks MOVW when a MOV immediate is not representable
    # (e.g. #0x2001), so catch it here instead of crashing on hardware.
    for a, mn, ops, is_code in rows:
        if not is_code or a in pool_targets:
            continue
        w = word_at(blob, base, a)
        if (w & 0x0FF00000) in (0x03000000, 0x03400000):
            problems.append("%s at %08X: MOVW/MOVT unavailable on NDS cores"
                            % (mn, a))
    if verbose:
        for a, mn, ops, is_code in rows:
            tag = "" if is_code else "  (pool)"
            extra = ""
            if a in pool_reads:
                t, val = pool_reads[a]
                extra = "   ; [%08X] = %08X" % (t, val)
            print("  %08X  %-9s %-28s%s%s" % (a, mn, ops, extra, tag))
    return problems