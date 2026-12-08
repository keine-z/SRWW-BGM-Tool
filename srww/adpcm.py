# -*- coding: utf-8 -*-
"""NDS IMA-ADPCM 编解码。

NDS 波形数据中的 ADPCM：连续半字节流（低半字节在前），4-bit 有符号；
数据起点带 4 字节头 [predicted s16][step index u8][pad u8]。
循环由硬件在 loopStart 处缓存/恢复解码器状态，因此编码为连续流即可无缝循环。
流式播放（STRM）改用 AdpcmEncoder：状态跨块延续，每块前置自己的上下文头。
"""
import struct

import numpy as np

IMA_STEPS = np.array([
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
    50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 229,
    253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963,
    1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327,
    3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442,
    11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794,
    32767,
], dtype=np.int32)

INDEX_ADJUST = np.array([-1, -1, -1, -1, 2, 4, 6, 8], dtype=np.int32)


def decode_adpcm(raw, predict=0, step_index=0):
    """解码 ADPCM 半字节流为 int16 numpy 数组。raw: bytes/bytearray。"""
    n = len(raw) * 2
    out = np.empty(n, dtype=np.int16)
    steps = IMA_STEPS
    adj = INDEX_ADJUST
    p = int(predict)
    si = int(step_index)
    idx = 0
    for byte in raw:
        for nib in (byte & 0x0F, byte >> 4):
            d = nib - 16 if nib >= 8 else nib
            step = steps[si]
            diff = step >> 3
            if d & 1: diff += step >> 2
            if d & 2: diff += step >> 1
            if d & 4: diff += step
            if d & 8: diff = -diff
            p += diff
            if p > 32767: p = 32767
            elif p < -32768: p = -32768
            si += adj[nib & 7]
            if si < 0: si = 0
            elif si > 88: si = 88
            out[idx] = p
            idx += 1
    return out


class AdpcmEncoder:
    """有状态 IMA-ADPCM 编码器：跨多次 encode() 保持 (predict, step_index)。

    流式播放需要它：每个缓冲块自带 4 字节上下文头，硬件从块头恢复解码器状态，
    所以块与块之间必须延续同一套状态，否则接缝处直流漂移直至削顶。
    """

    def __init__(self, predict=0, step_index=0):
        self.p = int(predict)
        self.si = int(step_index)

    def header(self):
        """当前状态打包成波形/缓冲块用的 4 字节 ADPCM 上下文头。"""
        p = max(-32768, min(32767, self.p))
        return struct.pack("<hBB", p, self.si & 0xFF, 0)

    def encode(self, samples):
        """编码 int16 采样并推进状态，返回半字节流 bytes（不含上下文头）。"""
        samples = np.asarray(samples, dtype=np.int32)
        n = len(samples)
        out = bytearray((n + 1) // 2)
        steps = IMA_STEPS
        adj = INDEX_ADJUST
        p = self.p
        si = self.si
        idx = 0
        for i in range(n):
            s = samples[i]
            diff = s - p
            step = steps[si]
            nib = 0
            if diff < 0:
                nib = 8
                diff = -diff
            if diff >= step:
                nib |= 4
                diff -= step
            if diff >= step >> 1:
                nib |= 2
                diff -= step >> 1
            if diff >= step >> 2:
                nib |= 1
            delta = step >> 3
            if nib & 1: delta += step >> 2
            if nib & 2: delta += step >> 1
            if nib & 4: delta += step
            p += -delta if nib & 8 else delta
            if p > 32767: p = 32767
            elif p < -32768: p = -32768
            si += adj[nib & 7]
            if si < 0: si = 0
            elif si > 88: si = 88
            if i & 1:
                out[idx] |= nib << 4
                idx += 1
            else:
                out[idx] = nib
        self.p, self.si = p, si
        return bytes(out)


def encode_adpcm(samples):
    """将 int16 单声道采样编码为 ADPCM（无状态入口，链式引擎用）。

    返回 (data: bytes, predict: int, step_index: int)。
    predict/step_index 写入波形记录头的 +C/+E 字段——必须是解码起点所需的
    初始状态（首采样预测值 + 初始步进索引 0），否则波形开头解码出错。
    """
    samples = np.asarray(samples, dtype=np.int32)
    # 起始预测值取第一个采样，减小开头毛刺
    p0 = int(max(-32768, min(32767, samples[0]))) if len(samples) else 0
    enc = AdpcmEncoder(p0, 0)
    return enc.encode(samples), p0, 0
