# -*- coding: utf-8 -*-
"""NDS ROM 读取与重建。

本 ROM 的 FNT 是汉化组的非标准精简结构，本模块只依赖 ROM 头与 FAT（标准 8 字节项）。
重建策略：默认保留首个文件之前的所有字节（头部/secure area/arm9/arm7/overlay/FNT/FAT/图标），
仅重排文件区并回填 FAT，最后修补头部字段与 CRC16。
传入 new_arm7 时允许 arm7.bin 增长：其后的系统区整体后移，头部绝对偏移同步修补。
"""
import struct

ALIGN_ROM = 0x200


def crc16_modbus(data):
    c = 0xFFFF
    for x in data:
        c ^= x
        for _ in range(8):
            c = (c >> 1) ^ 0xA001 if c & 1 else c >> 1
    return c


class NdsRom:
    def __init__(self, data):
        self.data = data
        if data[0:4] == b"\x00" * 4 or len(data) < 0x200:
            raise ValueError("不是有效的 NDS ROM")
        self.gamecode = data[0x0C:0x10].decode("ascii", "replace")
        self.fnt_off, self.fnt_size, self.fat_off, self.fat_size = \
            struct.unpack_from("<IIII", data, 0x40)
        self.file_count = self.fat_size // 8
        self.fat = [struct.unpack_from("<II", data, self.fat_off + 8 * i)
                    for i in range(self.file_count)]
        # 首文件偏移（文件区起点）
        self.files_start = min(o for o, e in self.fat if e > o) if self.file_count else len(data)
        # 检查文件区起点之后没有其他系统结构（本 ROM 满足）
        if self.files_start <= self.fat_off + self.fat_size:
            raise ValueError("ROM 布局异常：文件区与系统结构重叠")

    def file_size(self, fid):
        o, e = self.fat[fid]
        return e - o

    def read(self, fid):
        o, e = self.fat[fid]
        return self.data[o:e]

    def find_file_with_magic(self, magic):
        for i in range(self.file_count):
            o, e = self.fat[i]
            if e - o >= 4 and self.data[o:o + 4] == magic:
                return i
        return -1

    def rebuild(self, replacements, new_arm7=None):
        """replacements: {fid: bytes}。返回新 ROM 字节（原对象不变）。

        new_arm7: 替换 arm7.bin，允许增长。arm7 之后的系统区（FNT/FAT/图标/
        arm7 overlay）整体后移 delta，头部里所有绝对偏移同步修补；delta 取
        0x200 的整数倍，因此各结构原有的对齐关系逐一保持不变。
        """
        a7_off = struct.unpack_from("<I", self.data, 0x30)[0]
        a7_size = struct.unpack_from("<I", self.data, 0x3C)[0]
        a7_end = a7_off + a7_size
        if new_arm7 is None:
            delta = 0
            prefix = bytearray(self.data[:self.files_start])
        else:
            if len(new_arm7) < a7_size:
                raise ValueError("new_arm7 比原 arm7.bin 短，本方法只支持增长")
            if not (a7_off % ALIGN_ROM == 0 and a7_end < self.files_start):
                raise ValueError("ROM 布局异常：arm7.bin 未对齐或紧贴文件区")
            grow = len(new_arm7) - a7_size
            delta = (grow + ALIGN_ROM - 1) & ~(ALIGN_ROM - 1)
            prefix = bytearray(self.data[:a7_off])
            prefix += new_arm7
            prefix += b"\x00" * (delta - grow)
            prefix += self.data[a7_end:self.files_start]
            struct.pack_into("<I", prefix, 0x3C, len(new_arm7))
            # 头部里所有指向 arm7 之后的绝对偏移都要后移；0 表示「无此结构」
            for field in (0x40, 0x48, 0x50, 0x58, 0x68, 0x160):
                v = struct.unpack_from("<I", prefix, field)[0]
                if v == 0:
                    continue
                if not (v < a7_end or a7_end <= v < self.files_start):
                    raise ValueError("头部字段 %02X=%08X 落在文件区，无法平移"
                                     % (field, v))
                if v >= a7_end:
                    struct.pack_into("<I", prefix, field, v + delta)
        fat_off = self.fat_off + delta
        # 计算新文件布局：未改动的文件尽量保持原偏移（相对位移 delta）
        offs = []
        cursor = self.files_start + delta
        for fid in range(self.file_count):
            if fid in replacements:
                cur = (cursor + ALIGN_ROM - 1) & ~(ALIGN_ROM - 1)
                offs.append(cur)
                cursor = cur + len(replacements[fid])
            else:
                o, e = self.fat[fid]
                o += delta
                if o >= cursor and o % ALIGN_ROM == 0:
                    offs.append(o)
                    cursor = o + (e - self.fat[fid][0])
                else:
                    cur = (cursor + ALIGN_ROM - 1) & ~(ALIGN_ROM - 1)
                    offs.append(cur)
                    cursor = cur + (e - self.fat[fid][0])
        total = cursor
        # 写 FAT（大小不变，位置随系统区平移）
        for fid in range(self.file_count):
            new = replacements.get(fid)
            size = len(new) if new is not None else (self.fat[fid][1] - self.fat[fid][0])
            struct.pack_into("<II", prefix, fat_off + 8 * fid, offs[fid], offs[fid] + size)
        # 头部修补
        struct.pack_into("<I", prefix, 0x80, total)
        cap = 0
        while (0x20000 << cap) < total:
            cap += 1
        prefix[0x14] = cap
        struct.pack_into("<H", prefix, 0x15E, crc16_modbus(prefix[0:0x15E]))
        # 组装
        out = bytearray(prefix)
        if len(out) < total:
            out.extend(b"\x00" * (total - len(out)))
        for fid in range(self.file_count):
            new = replacements.get(fid)
            payload = new if new is not None else self.read(fid)
            out[offs[fid]:offs[fid] + len(payload)] = payload
        return bytes(out)


def patch_arm9_words(blob, patches):
    """把 {ARM9 运行时地址: u32} 就地写进 ROM 里的 arm9.bin，并重算头部 CRC16。

    arm9.bin 在头部区而不在 FAT 里，rebuild 不碰它，所以补丁只能在重建后的
    ROM 上打。0x6C 的 secure area CRC16 保持原样：本 ROM 的汉化补丁改过
    0x4000..0x7FFF 的明文代码却没更新它（实测任何 CRC16 变体都对不上），
    既然原值已经失效且游戏照常运行，就不去「顺手修」它。
    """
    out = bytearray(blob)
    a9o = struct.unpack_from("<I", out, 0x20)[0]
    a9ram = struct.unpack_from("<I", out, 0x28)[0]
    a9s = struct.unpack_from("<I", out, 0x2C)[0]
    for addr, word in sorted(patches.items()):
        o = a9o + (addr - a9ram)
        if not (a9o <= o <= a9o + a9s - 4):
            raise ValueError("补丁地址 %08X 不在 arm9.bin 内" % addr)
        struct.pack_into("<I", out, o, word & 0xFFFFFFFF)
    struct.pack_into("<H", out, 0x15E, crc16_modbus(out[0:0x15E]))
    return bytes(out)


# 256MB = 零售 NDS 卡带的实际上限（Kingdom Hearts Re-Coded / Band Hero）。
# 卡总线命令 B7h 带的是 32 位地址，不存在 28 位寻址极限；512MB 卡带属 DSi/3DS。
PAD_LIMIT = 0x10000000


def pad_rom_to_pow2(blob):
    """把 ROM 填充到不小于其长度的最小 2 的幂，并按填充后大小修补
    deviceSize@0x14 与头部 CRC16（usedSize@0x80 保持实际使用量不变）。

    用途：替换数据越过卡带容量边界时，把文件补齐成 2 的幂——模拟器/烧录卡
    按 2 的幂掩码寻址时全部地址自洽，越界波形即可读。超过 256MB 则超出零售
    NDS 卡带规格，填充也无法解决。"""
    n = len(blob)
    p = 1
    while p < n:
        p <<= 1
    if p > PAD_LIMIT:
        raise ValueError("ROM %.1fMB 超过 256MB（零售 NDS 卡带上限），"
                         "填充方案不可用，请减少替换数量" % (n / 1048576.0))
    buf = bytearray(blob)
    if p > n:
        buf.extend(b"\x00" * (p - n))
    cap = 0
    while (0x20000 << cap) < p:
        cap += 1
    buf[0x14] = cap
    struct.pack_into("<H", buf, 0x15E, crc16_modbus(buf[0:0x15E]))
    return bytes(buf)
