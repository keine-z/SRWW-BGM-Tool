# -*- coding: utf-8 -*-
"""SBNK 音色库解析与替换音色库生成。

实测布局:
  [SBNK][0xFEFF][0x0100][fileSize u32][u16 0x0010][u16 0x0001]
  ["DATA"][dataSize u32][32 字节 0][count u32]
  [乐器入口 x count: type u8][offset u16 (文件内绝对)][pad u8]
  乐器数据:
    type 1/2/3 直接乐器: NoteInfo 10B = [wave u16][arc u16][baseNote u8][atk][dec][sus][rel][pan]
    type 0x10 鼓组: [lo u8][hi u8] + (hi-lo+1) x [pad u8][type u8][NoteInfo 10B]
    type 0x11 键位分割: 8 x 边界键 u8 + 每区域 [pad][type][NoteInfo 10B]
"""
import struct

# NDS 包络时间近似（用于预览渲染）：值越大越快
def env_time(v, full):
    return (128 - (v & 0x7F)) / 128.0 * full


class NoteInfo:
    __slots__ = ("wave", "arc", "base_note", "attack", "decay", "sustain", "release", "pan")

    def __init__(self, wave, arc, base_note, attack, decay, sustain, release, pan):
        self.wave = wave
        self.arc = arc
        self.base_note = base_note
        self.attack = attack
        self.decay = decay
        self.sustain = sustain
        self.release = release
        self.pan = pan


class Bank:
    def __init__(self):
        self.instruments = [None] * 0  # 每项: None 或 (kind, data)

    # ---- 解析 ----

    @staticmethod
    def parse(data):
        if data[0:4] != b"SBNK":
            raise ValueError("不是 SBNK 文件: %r" % data[:4])
        count = struct.unpack_from("<I", data, 0x38)[0]
        bank = Bank()
        insts = []
        for i in range(count):
            t = data[0x3C + 4 * i]
            off = struct.unpack_from("<H", data, 0x3C + 4 * i + 1)[0]
            insts.append((t, off))
        bank.insts = insts
        bank.data = data
        return bank

    def note_info_for(self, inst_idx, key):
        """返回 (NoteInfo, region_pan)。找不到返回 None。"""
        if inst_idx < 0 or inst_idx >= len(self.insts):
            return None
        t, off = self.insts[inst_idx]
        d = self.data
        if t in (1, 2, 3):
            return _read_note_info(d, off)
        if t == 0x10:  # 鼓组
            lo, hi = d[off], d[off + 1]
            if not (lo <= key <= hi):
                return None
            rec = off + 2 + 12 * (key - lo)
            return _read_note_info(d, rec + 2)
        if t == 0x11:  # 键位分割
            bounds = list(d[off:off + 8])
            n = 0
            for b in bounds:
                if b == 0:
                    break
                n += 1
            prev = -1
            for i in range(n):
                if key <= bounds[i]:
                    rec = off + 8 + 12 * i
                    return _read_note_info(d, rec + 2)
                prev = bounds[i]
            return None
        return None


def _read_note_info(d, off):
    wave, arc, base, atk, dec, sus, rel, pan = struct.unpack_from("<HHBBBBBB", d, off)
    return NoteInfo(wave, arc, base, atk, dec, sus, rel, pan)


def build_replacement_bank(n_inst, release, pans=None, base_note=60):
    """生成替换用音色库：n_inst 个直接 PCM 乐器，wave i ← 该库波形档列表第 0 项的第 i 波形。

    release: 0-127，音符被停止时的淡出速度（越大越快）。
    """
    if pans is None:
        pans = [64] * n_inst
    infos = [struct.pack("<HHBBBBBB", i, 0, base_note, 127, 127, 127,
                         release & 0x7F, pans[i] & 0x7F)
             for i in range(n_inst)]
    data_off = 0x3C + 4 * n_inst
    offs, pos = [], data_off
    for inf in infos:
        offs.append(pos)
        pos += len(inf)
    entries = bytearray()
    for o in offs:
        entries += struct.pack("<BHB", 1, o, 0)
    file_size = pos
    out = bytearray(file_size)
    out[0:4] = b"SBNK"
    struct.pack_into("<HHIHH", out, 4, 0xFEFF, 0x0100, file_size, 0x0010, 0x0001)
    out[0x10:0x14] = b"DATA"
    struct.pack_into("<I", out, 0x14, file_size - 0x10)
    struct.pack_into("<I", out, 0x38, n_inst)
    out[0x3C:0x3C + len(entries)] = entries
    for i, inf in enumerate(infos):
        o = offs[i]
        out[o:o + len(inf)] = inf
    return bytes(out)
