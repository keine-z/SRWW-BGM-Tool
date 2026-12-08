# -*- coding: utf-8 -*-
"""SWAR 波形档与波形记录的解析/生成（SRW W 变体布局）。

SWAR 文件结构:
  [SWAR][ver u16=0xFEFF][blockSize u16=0x0100][fileSize u32][u16 0x0010][u16 0x0001]
  ["DATA"][dataSize u32 = fileSize-0x10][32 字节 0 保留区]
  [count u32][offsets u32 x count (文件内绝对偏移)]
  [波形记录 x count]

波形记录 (16 字节头 + 数据):
  [type u8 (0=PCM8,1=PCM16,2=ADPCM)][loop u8][rate u16 Hz][timer u16]
  [loopStart u16 采样点][loopLength u32 采样点][predict s16][stepIdx u8][pad u8]
"""
import struct
import numpy as np

from .adpcm import decode_adpcm, encode_adpcm

TYPE_PCM8, TYPE_PCM16, TYPE_ADPCM = 0, 1, 2

TIMER_DEN = 16753000  # 由本 ROM 内 (rate, timer) 样本拟合的安全常数


def calc_timer(rate):
    return max(1, int(TIMER_DEN // max(1, rate)))


class WaveRecord:
    __slots__ = ("wtype", "loop", "rate", "loop_start", "loop_length",
                 "predict", "step_idx", "data")

    def __init__(self, wtype, loop, rate, loop_start, loop_length,
                 predict, step_idx, data):
        self.wtype = wtype
        self.loop = loop
        self.rate = rate
        self.loop_start = loop_start
        self.loop_length = loop_length
        self.predict = predict
        self.step_idx = step_idx
        self.data = data

    def num_samples(self):
        if self.wtype == TYPE_PCM8:
            return len(self.data)
        if self.wtype == TYPE_PCM16:
            return len(self.data) // 2
        return len(self.data) * 2 - 8

    def decode(self):
        """解码为 int16 单声道 numpy 数组。"""
        if self.wtype == TYPE_PCM8:
            return np.frombuffer(self.data, dtype=np.int8).astype(np.int16)
        if self.wtype == TYPE_PCM16:
            return np.frombuffer(self.data, dtype="<i2").copy()
        return decode_adpcm(self.data, self.predict, self.step_idx)

    def serialize(self):
        head = struct.pack("<BBHHHIhBB", self.wtype, self.loop, self.rate,
                           calc_timer(self.rate), self.loop_start,
                           self.loop_length, self.predict, self.step_idx, 0)
        return head + self.data


def parse_wave_record(buf, off, end):
    wtype, loop, rate = struct.unpack_from("<BBH", buf, off)
    loop_start, loop_length, predict, step_idx = struct.unpack_from("<HIhB", buf, off + 6)
    return WaveRecord(wtype, loop, rate, loop_start, loop_length,
                      predict, step_idx, bytes(buf[off + 16:end]))


class Swar:
    """一个 SWAR 波形档（解析自 SDAT 内部文件字节）。"""

    def __init__(self, waves):
        self.waves = waves  # List[WaveRecord]

    @staticmethod
    def parse(data):
        if data[0:4] != b"SWAR":
            raise ValueError("not SWAR: %r" % data[:4])
        file_size = struct.unpack_from("<I", data, 8)[0]
        count = struct.unpack_from("<I", data, 0x38)[0]
        offs = [struct.unpack_from("<I", data, 0x3C + 4 * i)[0] for i in range(count)]
        offs.append(file_size)
        waves = [parse_wave_record(data, offs[i], offs[i + 1])
                 for i in range(count)]
        return Swar(waves)

    def serialize(self):
        records = [w.serialize() for w in self.waves]
        count = len(records)
        pos = 0x3C + 4 * count  # 记录紧随偏移表，无对齐填充（与原文件一致）
        offs = []
        for r in records:
            offs.append(pos)
            pos += len(r)
        file_size = pos
        out = bytearray(b"\x00" * file_size)
        out[0:4] = b"SWAR"
        struct.pack_into("<HHIHH", out, 4, 0xFEFF, 0x0100, file_size, 0x0010, 0x0001)
        out[0x10:0x14] = b"DATA"
        struct.pack_into("<I", out, 0x14, file_size - 0x10)
        struct.pack_into("<I", out, 0x38, count)
        for i, o in enumerate(offs):
            struct.pack_into("<I", out, 0x3C + 4 * i, o)
            out[o:o + len(records[i])] = records[i]
        return bytes(out)


def encode_wave(pcm, rate, loop_start, loop_end, use_adpcm=True):
    """把 int16 单声道 PCM 编码为 WaveRecord。

    loop_end == -1 表示循环到数据末尾。loop_start < 1 时写 1（0 在原数据中未出现，规避风险）。
    """
    pcm = np.asarray(pcm, dtype=np.int16)
    total = len(pcm)
    loop = 1 if loop_end is not None else 0
    ls = 1 if loop else 0
    ll = total - ls
    if loop:
        # loopStart 为 u16 字段：上限 65535（约 3 秒 @22050Hz）
        ls = max(1, min(int(loop_start), total - 1, 0xFFFF))
        le = total if loop_end in (None, -1) else min(int(loop_end), total)
        if le <= ls:
            le = total
        if ls & 1:  # 半字节/字节对齐，但不得低于 1（0 在原数据中未出现）
            ls += 1
            if ls >= le:
                ls = 1
        ll = le - ls
    if use_adpcm:
        data, predict, step_idx = encode_adpcm(pcm)
        return WaveRecord(TYPE_ADPCM, loop, rate, ls, ll, predict, step_idx, data)
    return WaveRecord(TYPE_PCM16, loop, rate, ls, ll, 0, 0,
                      pcm.astype("<i2", copy=False).tobytes())
