# -*- coding: utf-8 -*-
"""STRM 流式替换构建器：音频 → 定长块流 → SDAT 裸文件 → 曲目表 → blob → 新 ROM。

与旧链式引擎不同：不把整首歌塞进 620KB 声音堆，而是把音频切成 65536 样本/块
（32772 字节 + 252 字节静音垫）的连续 ADPCM 流，放进 SDAT 的一个裸文件；ARM9
每帧按乒乓协议把下一块读进主 RAM 缓冲，ARM7 用 TM2 计时切 SPU 通道。音质从此
只受卡带容量限制，采样率可以开到 32kHz 甚至 44.1kHz。

块长固定带来的唯一约束：循环区必须是偶数块（乒乓奇偶，见
strm_layout.stream_geometry_ok）。这里不截断也不拉伸音乐，而是反解 SPU 分频，
让循环区恰好落在偶数块上，再按块数精确重采样——循环区时长误差 <0.5%。
前奏也必须是整数块，所以循环起点会在源音频上平移最多 0.3 秒来对齐块边界
（前奏音高不变），采样率在目标值附近微调。详见 choose_geometry。

替换槽的 SSEQ 换成无声死循环（sseq.make_silent_seq）：游戏原本的播放/淡变/停止
路径照常跑完，SDK 播放器槽位正常初始化，ARM9 每帧把游戏音量镜像给流式通道。
"""
import math
import os
import struct

import numpy as np

from . import audiotool
from . import strm_arm7
from . import strm_arm9
from . import strm_layout as L
from .adpcm import AdpcmEncoder
from .ndsrom import NdsRom, pad_rom_to_pow2, patch_arm9_words
from .sdat import Sdat
from .sseq import make_silent_seq

SPU_CLOCK = 16756991.0          # SPU 采样时钟 = 33.513982MHz / 2
DEFAULT_RATE = 32000
RATE_CHOICES = (44100, 32000, 22050, 16000)
MIN_RATE, MAX_RATE = 4000, 48000
MAX_PITCH_ERR = 0.005           # 循环区时长相对误差上限（它无限重复，变调最刺耳）
MAX_RATE_DEV = 0.12             # 首选窗口：实际采样率相对目标值的偏离
MAX_LOOP_SHIFT = 0.30           # 为对齐块边界，循环起点最多平移的秒数
INITIAL_VOL = 0                 # 起播音量 0：游戏淡入时不会有 16ms 满幅爆音
MAX_CHUNKS = 0xFFFF             # 曲目表 total 是 u16
# 每块切换都会停通道再启动，且 ADPCM 启动要先读 4 字节上下文头（硬件先静音
# 8 个采样）。接缝处硬停在有声处就是一声滴答。块尾淡出到 0 再接静音垫，块首
# 从 0 淡入；淡变长度取 4ms（1.5ms 太陡，本身仍有可闻能量）。
SEAM_FADE_SEC = 0.004


class StreamSpec:
    """一次流式导入的全部信息（可序列化到项目 json）。"""

    def __init__(self, seq_idx, source, rate=DEFAULT_RATE, gain_db=0.0,
                 normalize=True, eq=True, loop_from=0.0, loop_end=-1.0,
                 fade_out=0.0):
        self.seq_idx = seq_idx
        self.source = source
        self.rate = rate                # 目标采样率（实际值由块对齐反解）
        self.gain_db = gain_db
        self.normalize = normalize
        self.eq = eq
        self.loop_from = loop_from      # 秒，相对剪掉首尾静音后的音频
        self.loop_end = loop_end        # 秒，-1 = 到末尾
        self.fade_out = float(fade_out)
        # analyze() 填充
        self.trim_head = 0.0
        self.trim_tail = 0.0
        self.duration = 0.0
        self.divisor = 0
        self.hw_rate = 0.0
        self.intro_chunks = 0
        self.body_chunks = 0
        self.total = 0
        self.loop = 0
        self.pitch_err = 0.0
        self.split_sec = 0.0            # 实际循环起点（块对齐后，秒）
        self.loop_shift = 0.0           # split_sec - loop_from
        self.rate_dev = 0.0             # 实际采样率 / 目标 - 1

    def to_json(self):
        return self.__dict__.copy()

    @staticmethod
    def from_json(d):
        s = StreamSpec(d["seq_idx"], d["source"], d.get("rate", DEFAULT_RATE),
                       d.get("gain_db", 0.0), d.get("normalize", True),
                       d.get("eq", True), d.get("loop_from", 0.0),
                       d.get("loop_end", -1.0), d.get("fade_out", 0.0))
        for k in ("trim_head", "trim_tail", "duration", "divisor", "hw_rate",
                  "intro_chunks", "body_chunks", "total", "loop", "pitch_err",
                  "split_sec", "loop_shift", "rate_dev"):
            if k in d:
                setattr(s, k, d[k])
        return s

    @property
    def stream_bytes(self):
        return self.total * L.CHUNK_BYTES


def choose_geometry(target_rate, intro_sec, body_sec):
    """反解 (循环区误差, 分频, 采样率, 前奏块数, 循环块数, 实际循环起点秒)。

    块长固定 65536 样本，前奏与循环区都必须是整数块，所以任意两个时长不可能
    同时精确命中（例：前奏 3.2s + 循环 20s 要求采样率 163kHz）。取舍如下：

      - 循环区时长误差 ≤ MAX_PITCH_ERR。它无限重复，整段变调最刺耳。
      - 前奏按整块播放，音高天然精确；代价是循环起点在源音频上平移最多
        MAX_LOOP_SHIFT 秒。挪一点接缝远好过让前奏变调 7%。
      - 采样率先在目标 ±MAX_RATE_DEV 内找，找不到再放宽到硬件允许范围，
        始终优先最接近目标值的（采样率只影响音质，不影响正确性）。

    无可行解返回 None，由调用方决定退路（把前奏并入循环区重试）。
    """
    cs = L.CHUNK_SAMPLES
    bc_lo = max(2, int(math.ceil(body_sec * MIN_RATE / cs)))
    bc_hi = min(MAX_CHUNKS, int(body_sec * MAX_RATE / cs))
    bc_lo += bc_lo & 1                      # 循环区必须偶数块（乒乓奇偶）
    best_win, best_any = None, None
    for bc in range(bc_lo, bc_hi + 1, 2):
        d = int(round(SPU_CLOCK * body_sec / (bc * cs)))
        if d < 1:
            continue
        f = SPU_CLOCK / d
        if not (MIN_RATE <= f <= MAX_RATE):
            continue
        chunk_sec = cs / f
        eb = abs(bc * chunk_sec - body_sec) / body_sec
        if eb > MAX_PITCH_ERR:
            continue
        ic = int(round(intro_sec / chunk_sec))
        if ic + bc > MAX_CHUNKS:
            continue
        split = ic * chunk_sec
        shift = abs(split - intro_sec)
        if shift > MAX_LOOP_SHIFT:
            continue
        dev = abs(f / target_rate - 1.0)
        cand = (eb, d, f, ic, bc, split)
        key = (dev, shift)
        if best_any is None or key < best_any[0]:
            best_any = (key, cand)
        if dev <= MAX_RATE_DEV and (best_win is None or key < best_win[0]):
            best_win = (key, cand)
    pick = best_win or best_any
    return pick[1] if pick else None


def analyze(spec):
    """加载音频、剪首尾静音、定循环区，反解块几何。不写 ROM。"""
    x, sr_in = audiotool.load_audio(spec.source)
    x, th, tt = audiotool.trim_silence(x, sr_in)
    spec.trim_head, spec.trim_tail = th, tt
    dur = len(x) / float(sr_in)
    spec.duration = dur
    lf = max(0.0, min(float(spec.loop_from), dur))
    le = dur if spec.loop_end < 0 else max(lf, min(float(spec.loop_end), dur))
    spec.loop_from, spec.loop_end = lf, le
    if le <= 0.0:
        raise ValueError("循环区长度为 0（loop_from=%.2f loop_end=%.2f 时长=%.2f）"
                         % (lf, le, dur))
    geo = choose_geometry(spec.rate, lf, le - lf) if lf > 0.0 else None
    if geo is not None and geo[3] == 0:
        geo = None            # 前奏不足半块：并入循环区重解，否则循环区时长对不上
    if geo is None:
        # 退路：前奏并入循环区，整曲从头循环（不丢音频，只是循环点回到 0）
        geo = choose_geometry(spec.rate, 0.0, le)
    if geo is None:
        raise ValueError(
            "循环区 %.2f 秒无法块对齐：一块 %.2f~%.2f 秒，循环区须为偶数块，"
            "最短 %.2f 秒（2 块 @%dHz）。请加长循环区，或改用链式引擎。"
            % (le - lf, L.CHUNK_SAMPLES / float(MAX_RATE),
               L.CHUNK_SAMPLES / float(MIN_RATE),
               2.0 * L.CHUNK_SAMPLES / MAX_RATE, MAX_RATE))
    err, d, f, ic, bc, split = geo
    if split >= le:
        raise ValueError("块对齐后循环起点 %.2fs 越过循环终点 %.2fs" % (split, le))
    spec.divisor, spec.hw_rate = d, f
    spec.intro_chunks, spec.body_chunks = ic, bc
    spec.total, spec.loop = ic + bc, ic
    spec.pitch_err = err
    spec.split_sec = split
    spec.loop_shift = split - lf
    spec.rate_dev = f / float(spec.rate) - 1.0
    if not L.stream_geometry_ok(spec.total, spec.loop):
        raise ValueError("块几何不满足乒乓约束: total=%d loop=%d" % (spec.total, spec.loop))
    return spec


def _apply_seam_fades(pcm, rate, total):
    """每块首尾半余弦淡出/淡入，让硬件换块的静音缺口落在近零信号上。

    每个块都要单独起播（停通道 -> 读上下文头 -> 出声），块首硬件先静音 8 个
    采样，停止瞬间输出陡降为 0；若接缝处音乐有幅度，就是一次「滴答」。淡变
    只有 SEAM_FADE_SEC 量级，循环回绕（末块 -> 循环块）同样被覆盖。
    """
    n = int(round(SEAM_FADE_SEC * rate))
    if n < 2:
        return pcm
    n = min(n, L.CHUNK_SAMPLES // 4)
    g = (0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, n, dtype=np.float32)))
    pcm = pcm.copy()
    for k in range(total):
        o = k * L.CHUNK_SAMPLES
        pcm[o:o + n] *= g
        pcm[o + L.CHUNK_SAMPLES - n:o + L.CHUNK_SAMPLES] *= g[::-1]
    return pcm


def render_pcm(spec):
    """处理音频并拼成 total*65536 个 int16 样本（前奏块 + 循环块）。

    响度链在整轨上跑一次再切分，前奏与循环区响度一致（链式引擎修「一大一小」
    的同一套闭环管线）。切分点用 analyze 反解出的 split_sec（块边界对齐后的
    实际循环起点），两段各自精确重采样到块数，接缝处采样值连续。
    """
    x, sr_in = audiotool.load_audio(spec.source)
    a = int(spec.trim_head * sr_in)
    b = len(x) - int(spec.trim_tail * sr_in)
    if b > a:
        x = x[a:b]
    mono = x.mean(axis=1, dtype=np.float32)
    mono = audiotool.loudness_chain(mono, sr_in, normalize=spec.normalize,
                                    eq=spec.eq, gain_db=spec.gain_db)
    n_intro = int(round(spec.split_sec * sr_in))
    n_end = len(mono) if spec.loop_end < 0 else int(round(spec.loop_end * sr_in))
    n_end = max(n_intro + 1, min(n_end, len(mono)))
    parts = []
    if spec.intro_chunks:
        parts.append(audiotool.resample_n(mono[:n_intro],
                                          spec.intro_chunks * L.CHUNK_SAMPLES))
    body = audiotool.resample_n(mono[n_intro:n_end],
                                spec.body_chunks * L.CHUNK_SAMPLES)
    if spec.fade_out > 0:
        n = min(len(body), int(spec.fade_out * spec.hw_rate))
        if n > 0:
            g = 0.5 + 0.5 * np.cos(np.linspace(0.0, np.pi, n, dtype=np.float32))
            body = body.copy()
            body[-n:] *= g
    parts.append(body)
    pcm = np.concatenate(parts) if len(parts) > 1 else parts[0]
    if len(pcm) != spec.total * L.CHUNK_SAMPLES:
        raise ValueError("PCM 长度 %d != total*65536 %d"
                         % (len(pcm), spec.total * L.CHUNK_SAMPLES))
    pcm = _apply_seam_fades(pcm, spec.hw_rate, spec.total)
    return np.clip(pcm * 32767.0, -32768, 32767).astype(np.int16)


def encode_stream(spec, progress=None):
    """把整轨编码成 total 个 [4B 上下文头][0x8000 数据] 块，状态跨块延续。"""
    pcm = render_pcm(spec)
    first = int(np.clip(pcm[0], -32768, 32767))
    enc = AdpcmEncoder(first, 0)
    out = bytearray(spec.stream_bytes)
    pos = 0
    for k in range(spec.total):
        seg = pcm[k * L.CHUNK_SAMPLES:(k + 1) * L.CHUNK_SAMPLES]
        out[pos:pos + 4] = enc.header()
        data = enc.encode(seg)
        if len(data) != L.CHUNK_BYTES - 4:
            raise ValueError("块 %d 编码长度 %d != %d" % (k, len(data), L.CHUNK_BYTES - 4))
        out[pos + 4:pos + L.CHUNK_BYTES] = data
        pos += L.CHUNK_BYTES
        if progress:
            progress((k + 1) / float(spec.total))
    return bytes(out)


def build_blob(songtab):
    """拼出追加到 arm7.bin 末尾的 blob：两个 CPU 的代码 + 曲目表，其余全零。

    状态区/CMD/STATUS/两个缓冲都必须显式写零——它们是 arm7.bin 镜像的一部分，
    引导时按 arm7_size 原样搬进主 RAM，所以初值由这里决定，不靠 RAM 上电状态。
    """
    a7, _ = strm_arm7.build()
    a9, _ = strm_arm9.build()
    if len(a7) > L.A7_CODE_SIZE:
        raise ValueError("ARM7 代码 %d 超出 %d" % (len(a7), L.A7_CODE_SIZE))
    if len(a9) > L.A9_CODE_SIZE:
        raise ValueError("ARM9 代码 %d 超出 %d" % (len(a9), L.A9_CODE_SIZE))
    if len(songtab) != L.SONGTAB_SIZE:
        raise ValueError("曲目表 %d != %d" % (len(songtab), L.SONGTAB_SIZE))
    blob = bytearray(L.BLOB_SIZE)
    for addr, data in ((L.A7_CODE, a7), (L.A9_CODE, a9), (L.SONGTAB, songtab)):
        o = addr - L.BLOB_BASE
        if not (0 <= o and o + len(data) <= len(blob)):
            raise ValueError("blob 放置越界: %08X +%d" % (addr, len(data)))
        blob[o:o + len(data)] = data
    # Arming table: a9_play writes these BL words into HOOK_FRAME/HOOK_STOP at
    # runtime (deferred arming). Filled post-assembly because a9_stop's address
    # depends on the arming prologue size.
    hw = strm_arm9.hook_words()
    for off, site in ((L.A9_ARM_FRAME, L.HOOK_FRAME), (L.A9_ARM_STOP, L.HOOK_STOP)):
        o = (L.A9_STATE - L.BLOB_BASE) + off
        struct.pack_into("<I", blob, o, hw[site])
    # New 3-entry scatter table in the padding gap. desc0/desc1 are the stock
    # regions verbatim; desc2 copies the whole blob from the load point to
    # BLOB_BASE (free ARM7-region main RAM) so it survives the game clobbering
    # the load point. build_rom redirects the scatter header to this table and
    # verifies the stock descriptors against the ROM. The table is written at
    # its LOAD-time offset (A7_DESC_START - BLOB_LOAD): the loader reads it there
    # at boot, before desc2 moves the blob to its runtime address.
    desc = (struct.pack("<III", *L.A7_DESC0)
            + struct.pack("<III", *L.A7_DESC1)
            + struct.pack("<III", L.A7_BLOB_DST, L.A7_BLOB_COPY, 0))
    o = L.A7_DESC_START - L.BLOB_LOAD
    blob[o:o + len(desc)] = desc
    return bytes(blob)


def _check_hooks(data, rom):
    """逐字核对四个补丁点的原指令，防止 ROM 版本对不上。"""
    hint = ("若这是本工具生成的流式 ROM，请改用原版 ROM 重新生成——"
            "流式补丁不能叠加（链式替换过的 ROM 可以用，它不动这四个点）。")
    a9o = struct.unpack_from("<I", data, 0x20)[0]
    a9ram = struct.unpack_from("<I", data, 0x28)[0]
    for site in (L.HOOK_FRAME, L.HOOK_PLAY, L.HOOK_STOP):
        o = a9o + (site - a9ram)
        got = struct.unpack_from("<I", data, o)[0]
        if got != L.ORIG_WORDS[site]:
            raise ValueError("ARM9 补丁点 %08X 原指令 %08X != 预期 %08X（ROM 版本不符）。%s"
                             % (site, got, L.ORIG_WORDS[site], hint))
    a7o = struct.unpack_from("<I", data, 0x30)[0]
    o = a7o + (L.HOOK_A7_IMG - L.A7_IMG_BASE)
    got = struct.unpack_from("<I", data, o)[0]
    if got != L.ORIG_WORDS[L.HOOK_A7_IMG]:
        raise ValueError("ARM7 补丁点 %08X 原指令 %08X != 预期 %08X（ROM 版本不符）。%s"
                         % (L.HOOK_A7_IMG, got, L.ORIG_WORDS[L.HOOK_A7_IMG], hint))
    return a7o


def _patch_scatter(a7):
    """Redirect the ARM7 scatter header to the new 3-entry table in the blob.

    Verifies the stock header and both stock descriptors against the expected
    constants first (fail loudly on a different ROM), then points descStart /
    descEnd at A7_DESC_START. srcBase is left untouched: the src cursor is
    continuous across descriptors, so the new third region still reads the
    whole blob from the load point (A7_SRC_CURSOR). The new table itself is
    written by build_blob.
    """
    ho = L.A7_SCATTER_HDR - L.A7_IMG_BASE
    ds, de, sb = struct.unpack_from("<III", a7, ho)
    if (ds, de, sb) != (L.A7_SRC_CURSOR, L.BLOB_LOAD, L.A7_SCATTER_SRC):
        raise ValueError("ARM7 scatter 头不符: descStart=%08X descEnd=%08X srcBase=%08X"
                         "（ROM 版本不符）" % (ds, de, sb))
    do = L.A7_SRC_CURSOR - L.A7_IMG_BASE
    d0 = struct.unpack_from("<III", a7, do)
    d1 = struct.unpack_from("<III", a7, do + 12)
    if d0 != L.A7_DESC0 or d1 != L.A7_DESC1:
        raise ValueError("ARM7 scatter 描述符不符: %s / %s（ROM 版本不符）"
                         % (d0, d1))
    struct.pack_into("<II", a7, ho, L.A7_DESC_START, L.A7_DESC_END)


def _sdat_file_offsets(sd_bytes):
    """SDAT 内各文件数据的绝对偏移（FAT 块 entry[i].offset，第 3 个块）。"""
    fat_off = struct.unpack_from("<I", sd_bytes, 0x10 + 8 * 2)[0]
    n = struct.unpack_from("<I", sd_bytes, fat_off + 8)[0]
    return [struct.unpack_from("<I", sd_bytes, fat_off + 0x0C + 16 * i)[0]
            for i in range(n)]


def build_rom(rom_path, specs, out_path, progress=None, pad=True):
    """把多个 StreamSpec 一次性写成流式 ROM。返回 (字节数, 摘要列表)。

    pad=True：替换数据越过原卡带容量边界时，把 ROM 填充到声明容量（2 的幂）。
    原 ROM 62.8MB / 声明 64MB，流式音频很容易越过——填充后仅限模拟器/烧录卡。
    """
    data = open(rom_path, "rb").read()
    rom = NdsRom(data)
    sdat_fid = rom.find_file_with_magic(b"SDAT")
    if sdat_fid < 0:
        raise ValueError("ROM 中未找到 SDAT 音频档案")
    a7o = _check_hooks(data, rom)
    sd = Sdat.parse(rom.read(sdat_fid))
    if len(specs) > L.SONGTAB_COUNT:
        raise ValueError("最多 %d 首流式曲目" % L.SONGTAB_COUNT)

    songtab = bytearray(L.SONGTAB_SIZE)
    info = []
    used = set()
    file_ids = []
    for k, sp in enumerate(specs):
        if not (0 <= sp.seq_idx < len(sd.seqs)):
            raise ValueError("槽位 %d 超出序列数 %d" % (sp.seq_idx, len(sd.seqs)))
        if sp.seq_idx >= L.SONGTAB_COUNT:
            raise ValueError("槽位 %d 超出曲目表容量 %d" % (sp.seq_idx, L.SONGTAB_COUNT))
        if sp.seq_idx in used:
            raise ValueError("槽位 %d 重复" % sp.seq_idx)
        used.add(sp.seq_idx)
        analyze(sp)
        if progress:
            progress((k + 0.1) / (len(specs) + 1),
                     "编码槽位%02d %s" % (sp.seq_idx + 1, os.path.basename(sp.source)))
        stream = encode_stream(
            sp, progress=(lambda f, k=k: progress((k + 0.1 + 0.8 * f) / (len(specs) + 1),
                                                  "编码槽位%02d" % (sp.seq_idx + 1)))
            if progress else None)
        file_id = sd.add_file(stream)
        file_ids.append(file_id)
        seq_fid = sd.seqs[sp.seq_idx].file_id
        sd.set_file(seq_fid, make_silent_seq(sd.files[seq_fid]))
        ent = L.song_entry(file_id, 0, sp.total, sp.loop, sp.divisor, INITIAL_VOL)
        o = sp.seq_idx * L.SONG_ENTRY_SIZE
        songtab[o:o + L.SONG_ENTRY_SIZE] = ent
        info.append("槽位%02d ← %s（%.0fHz，%d块=%.1fs，循环起点第%d块=%.1fs，"
                    "循环区时长误差%.3f%%，%.2fMB）"
                    % (sp.seq_idx + 1, os.path.basename(sp.source), sp.hw_rate,
                       sp.total, sp.total * L.CHUNK_SAMPLES / sp.hw_rate,
                       sp.loop, sp.split_sec,
                       sp.pitch_err * 100.0, len(stream) / 1048576.0))
        if sp.intro_chunks == 0 and sp.loop_from > 0.05:
            info.append("  注：前奏 %.2fs 不足一块（%.2fs），已并入循环区，整曲从头循环"
                        % (sp.loop_from, L.CHUNK_SAMPLES / sp.hw_rate))
        elif abs(sp.loop_shift) > 0.02:
            info.append("  注：循环起点 %.2fs → %.2fs（%+.2fs，为对齐块边界；前奏音高不变）"
                        % (sp.loop_from, sp.split_sec, sp.loop_shift))
        if abs(sp.rate_dev) > 0.02:
            info.append("  注：采样率 %d → %.0fHz（%+.1f%%，块对齐所需）"
                        % (sp.rate, sp.hw_rate, sp.rate_dev * 100.0))

    if progress:
        progress(0.95, "重建 SDAT / ROM …")
    a7s = struct.unpack_from("<I", data, 0x3C)[0]
    a7 = bytearray(data[a7o:a7o + a7s])
    _patch_scatter(a7)
    off = L.HOOK_A7_IMG - L.A7_IMG_BASE
    struct.pack_into("<I", a7, off, L.bl_word(L.RT_HOOK_SITE, L.A7_CODE))
    a7 += build_blob(bytes(songtab))

    out = rom.rebuild({sdat_fid: sd.serialize()}, new_arm7=bytes(a7))
    # Only HOOK_PLAY is patched at build time. HOOK_FRAME and HOOK_STOP stay
    # stock: a9_play arms them at runtime once the blob is executable for ARM9
    # (arming them at build time black-screens early boot).
    a9patches = strm_arm9.hook_words()
    a9patches.pop(L.HOOK_FRAME, None)
    a9patches.pop(L.HOOK_STOP, None)
    out = patch_arm9_words(out, a9patches)
    orig_cap = data[0x14]
    if pad and out[0x14] > orig_cap:
        out = pad_rom_to_pow2(out)
        info.append("已填充到 %.0fMB（2 的幂，容量标记/CRC 已同步）——"
                    "仅限模拟器/烧录卡，真机无此容量卡带。" % (len(out) / 1048576.0))
    elif out[0x14] > orig_cap:
        info.append("警告：数据 %.2fMB 越过原容量 %.0fMB，未填充；"
                    "部分模拟器/烧录卡会读不到越界波形。"
                    % (len(out) / 1048576.0, 0x20000 << orig_cap))
    with open(out_path, "wb") as f:
        f.write(out)
    if progress:
        progress(1.0, "完成")
    return len(out), info


def preview_pcm(spec):
    """流式替换后的精确试听：解码每个块（用块自带的上下文头）再拼接。"""
    from .adpcm import decode_adpcm
    pcm = render_pcm(spec)
    enc = AdpcmEncoder(int(np.clip(pcm[0], -32768, 32767)), 0)
    chunks = []
    for k in range(spec.total):
        seg = pcm[k * L.CHUNK_SAMPLES:(k + 1) * L.CHUNK_SAMPLES]
        hdr = enc.header()
        data = enc.encode(seg)
        p, si, _ = struct.unpack("<hBB", hdr)
        chunks.append(decode_adpcm(data, p, si))
    return np.concatenate(chunks)


def preview_wav_bytes(spec):
    import io
    import wave as wavemod
    buf = io.BytesIO()
    pcm = preview_pcm(spec)
    w = wavemod.open(buf, "wb")
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(int(round(spec.hw_rate)))
    w.writeframes(pcm.tobytes())
    w.close()
    return buf.getvalue()