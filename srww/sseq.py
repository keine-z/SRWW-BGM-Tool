# -*- coding: utf-8 -*-
"""SSEQ 序列解析辅助（2026-10-26 驱动逆向修正版语义）。

实测布局:
  [SSEQ][0xFEFF][0x0100][fileSize u32][u16 0x0010][u16 0x0001]
  ["DATA"][dataSize u32][a32 u32 = 指令流在文件内的绝对偏移][指令流]

指令地址（openTrack/jump/call）以指令流起点（a32）为基准。

指令长度（ARM7 解释器 0x02388B88 反汇编 + 出厂数据验证）:
  音符  = [key][vel u8][gate VLQ]
  0x80 wait = VLQ；0x81 program = VLQ
  0x93 openTrack = track u8 + u24（5B）；0x94 jump / 0x95 call = u24（4B）
  0xA0-0xA2 = u8 前缀（2B）；0xB0-0xBF = varidx u8 + u16（4B）
  0xC0-0xDF = u8 参数（2B）；0xE0-0xE3 = u16 参数（3B）
  0xFC 嵌套循环（1B）；0xFD return（1B）；0xFE allocate u16（3B）；0xFF fin（1B）
tick 速率 = tempo × 0.8（96/s @120，实机校准）
"""
import struct


def vlq_value(buf, pos):
    """读 VLQ，返回 (值, 字节数)。"""
    v = 0
    n = 0
    while pos + n < len(buf) and n < 4:
        b = buf[pos + n]
        n += 1
        v = (v << 7) | (b & 0x7F)
        if not (b & 0x80):
            break
    return v, n


def cmd_length(buf, pos):
    """返回 buf[pos] 处指令的总长度（含操作码）。"""
    op = buf[pos]
    if op < 0x80:                       # 音符: key + vel + gate VLQ
        _, n = vlq_value(buf, pos + 2)
        return 2 + n
    if op in (0x80, 0x81):              # wait / program: VLQ
        _, n = vlq_value(buf, pos + 1)
        return 1 + n
    if op == 0x93:
        return 5
    if op in (0x94, 0x95):
        return 4
    if 0xA0 <= op <= 0xA2:
        return 2
    if 0xB0 <= op < 0xC0:
        return 4                        # varidx u8 + u16
    if op in (0xE0, 0xE1, 0xE2, 0xE3):
        return 3
    if op == 0xFE:
        return 3
    if 0x82 <= op <= 0xDF:
        return 2
    return 1


def parse_sseq(data):
    """返回 (a32, 指令流 bytes)。"""
    if data[0:4] != b"SSEQ":
        raise ValueError("不是 SSEQ 文件: %r" % data[:4])
    file_size = struct.unpack_from("<I", data, 8)[0]
    a32 = struct.unpack_from("<I", data, 0x18)[0]
    return a32, bytes(data[a32:file_size])


def vlq_bytes(v):
    """把整数编成 VLQ（高位在前，续字节置 bit7）。"""
    v = int(v)
    out = [v & 0x7F]
    v >>= 7
    while v:
        out.append((v & 0x7F) | 0x80)
        v >>= 7
    return bytes(reversed(out))


def silent_loop_body(ticks=96):
    """无声无限循环指令流（流式替换槽用）。

    游戏的播放/淡入淡出/停止路径必须照常跑完，才能把 SDK 播放器槽位初始化好
    （音量由 0x0200F648 经 SDK 调用覆盖，改 INFO 里的 seq vol 无效）。
    所以保留一条正常序列，只是不发声、永不结束：
      allocateTracks(仅主轨) → tempo/vol/pan → wait → jump 回 wait
    出厂 seq3 的主轨同样是「零音符 + wait/jump 死循环」，实机可正常保持播放态。
    """
    head = bytes([0xFE, 0x01, 0x00,        # allocateTracks: 只留主轨，省声音堆
                  0xC7, 0x00,              # notewait off
                  0xE1, 120 & 0xFF, 120 >> 8,   # tempo 120
                  0xC1, 0x00,              # 轨道音量 0
                  0xC0, 0x40])             # 声像居中
    wait = b"\x80" + vlq_bytes(ticks)
    body = head + wait
    body += b"\x94" + struct.pack("<I", len(head))[:3]   # jump 回 wait
    return body + b"\xFF"


def make_silent_seq(orig):
    """把原 SSEQ 文件的指令流换成无声死循环，文件头与长度保持不变。"""
    a32, _ = parse_sseq(orig)
    body = silent_loop_body()
    if a32 + len(body) > len(orig):
        raise ValueError("原 SSEQ 文件太短，放不下无声循环 (%d < %d)"
                         % (len(orig), a32 + len(body)))
    out = bytearray(orig)
    out[a32:a32 + len(body)] = body
    for i in range(a32 + len(body), len(out)):
        out[i] = 0xFF
    return bytes(out)
