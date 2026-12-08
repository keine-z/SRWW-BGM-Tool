# -*- coding: utf-8 -*-
"""SDAT 音频档案解析/重建（SRW W 变体布局，u32 字段）。

布局（均已用 ROM 实测验证）:
  SDAT 头 0x10 字节 + 4 个块 [u32 offset][u32 size]: SYMB / INFO / FAT / FILE
  SYMB: [SYMB][size][8 x u32 表偏移(seq,seqArc,bank,waveArc,player,group,player2,stream)]
        每表 [count u32][字符串偏移 u32 x count (SYMB 内相对)]，字符串池在尾部
  INFO: [INFO][size][8 x u32 表偏移]
        每表 [count u32][记录偏移 u32 x count (INFO 内相对)] + 记录（紧随数组，无填充）
        seq 记录 12B: [fileId u32][bank u16][vol u8][chPr u8][plPr u8][player u8][pad u16]
        seqArc 记录 4B: [fileId u32]
        bank 记录 12B: [fileId u32][wa0 u16][wa1 u16][wa2 u16][wa3 u16]  (0xFFFF=无)
        waveArc 记录 4B: [fileId u32]
        player 记录 8B: [u32][u32]（原样保留）
  FAT:  [FAT ][size][count u32] + 每文件 16B [offset u32(SDAT绝对)][size u32][0][0]
  FILE: [FILE][size][count u32][4 x u32 0] + 数据（SDAT 绝对 32 字节对齐，0 填充）

SYMB 策略：始终原样回写。SYMB 只存调试用符号名，游戏按 id 访问资源；
新增记录没有符号名不影响播放，却避免重排字符串池引入的风险。
"""
import struct

INFO, FAT = 1, 2
ALIGN_FILE = 0x20


class SeqInfo:
    __slots__ = ("file_id", "bank", "vol", "ch_pr", "pl_pr", "player", "pad")

    def __init__(self, file_id, bank, vol, ch_pr, pl_pr, player, pad=0):
        self.file_id = file_id
        self.bank = bank
        self.vol = vol
        self.ch_pr = ch_pr
        self.pl_pr = pl_pr
        self.player = player
        self.pad = pad


class BankInfo:
    __slots__ = ("file_id", "wave_arcs")

    def __init__(self, file_id, wave_arcs):
        self.file_id = file_id
        self.wave_arcs = list(wave_arcs)  # 4 个 u16，0xFFFF 表示空


class Sdat:
    def __init__(self):
        self.ver = 0xFEFF
        self.block_size = 0x0100
        self.tail_u16 = (0x0010, 0x0001)
        self.seqs = []          # List[SeqInfo]
        self.seq_arcs = []      # List[int fileId]
        self.banks = []         # List[BankInfo]
        self.wave_arcs = []     # List[int fileId]
        self.players = []       # 原样 8 字节
        self.files = []         # List[bytes]
        self.fat_extra = []     # 每项 (x, y)
        self.symb_raw = b""

    # ---------------- 解析 ----------------

    @staticmethod
    def parse(data):
        sd = Sdat()
        if data[0:4] != b"SDAT":
            raise ValueError("不是 SDAT 文件: %r" % data[:4])
        sd.ver, sd.block_size = struct.unpack_from("<HH", data, 4)
        sd.tail_u16 = struct.unpack_from("<HH", data, 0x0C)
        offs = [struct.unpack_from("<II", data, 0x10 + 8 * i) for i in range(4)]

        io, isz = offs[INFO]
        table_offs = [struct.unpack_from("<I", data, io + 8 + 4 * i)[0] for i in range(8)]
        bounds = list(table_offs) + [io + isz]

        def read_table(idx, parse_rec):
            start, end = bounds[idx], bounds[idx + 1]
            count = struct.unpack_from("<I", data, io + start)[0]
            rec_offs = [struct.unpack_from("<I", data, io + start + 4 + 4 * i)[0]
                        for i in range(count)]
            recs = []
            for k, ro in enumerate(rec_offs):
                rend = rec_offs[k + 1] if k + 1 < count else end
                if parse_rec is not None:
                    recs.append(parse_rec(data, io + ro))
                else:
                    recs.append(bytes(data[io + ro:io + ro + (rend - ro)]))
            return recs

        sd.seqs = read_table(0, lambda d, p: SeqInfo(*struct.unpack_from("<IHBBBBH", d, p)))
        sd.seq_arcs = read_table(1, lambda d, p: struct.unpack_from("<I", d, p)[0])
        sd.banks = read_table(2, lambda d, p: BankInfo(
            struct.unpack_from("<I", d, p)[0], struct.unpack_from("<HHHH", d, p + 4)))
        sd.wave_arcs = read_table(3, lambda d, p: struct.unpack_from("<I", d, p)[0])
        sd.players = read_table(4, None)
        for idx in (5, 6, 7):
            c = struct.unpack_from("<I", data, io + bounds[idx])[0]
            if c:
                raise ValueError("group/player2/stream 表非空 (count=%d)，本工具不支持" % c)

        fo, fsz = offs[FAT]
        fcnt = struct.unpack_from("<I", data, fo + 8)[0]
        for i in range(fcnt):
            o, s, x, y = struct.unpack_from("<IIII", data, fo + 0x0C + 16 * i)
            sd.fat_extra.append((x, y))
            sd.files.append(bytes(data[o:o + s]))

        so, ssz = offs[0]
        sd.symb_raw = bytes(data[so:so + ssz])
        return sd

    # ---------------- 修改接口 ----------------

    def set_file(self, file_id, data):
        self.files[file_id] = data

    def set_seq_bank(self, seq_idx, bank_id):
        self.seqs[seq_idx].bank = bank_id

    def add_file(self, data):
        """新增一个裸文件（不挂任何 INFO 表），返回 fileId。

        流式播放器用 SDAT_ReadFile 按 fileId + 偏移直接读缓冲块，
        不需要 STRM INFO 记录，所以只进 FAT/FILE。
        """
        file_id = len(self.files)
        self.files.append(data)
        self.fat_extra.append((0, 0))
        return file_id

    def add_wavearc(self, swar_bytes):
        """新增波形档记录，返回新 waveArc id。"""
        file_id = len(self.files)
        self.files.append(swar_bytes)
        self.fat_extra.append((0, 0))
        self.wave_arcs.append(file_id)
        return len(self.wave_arcs) - 1

    def add_bank(self, bank_bytes, wave_arc_ids):
        """新增音色库记录（引用给定 waveArc id），返回新 bank id。"""
        file_id = len(self.files)
        self.files.append(bank_bytes)
        self.fat_extra.append((0, 0))
        was = list(wave_arc_ids) + [0xFFFF] * (4 - len(wave_arc_ids))
        self.banks.append(BankInfo(file_id, was[:4]))
        return len(self.banks) - 1

    # ---------------- 序列化 ----------------

    def serialize(self):
        info = self._build_info()
        symb = self.symb_raw
        n = len(self.files)
        fat_size = 0x0C + 16 * n
        # FILE 块起始（SDAT 绝对），块间 4 字节对齐
        fbase = (0x40 + len(symb) + 3) & ~3
        fbase = (fbase + len(info) + 3) & ~3
        fbase = (fbase + fat_size + 3) & ~3

        # 文件按 SDAT 绝对地址 32 字节对齐
        offs_abs = []
        cur = fbase + 0x1C
        for f in self.files:
            cur = (cur + ALIGN_FILE - 1) & ~(ALIGN_FILE - 1)
            offs_abs.append(cur)
            cur += len(f)
        total = (cur + ALIGN_FILE - 1) & ~(ALIGN_FILE - 1)  # 末尾补齐到 32 字节

        fat = bytearray(fat_size)
        fat[0:4] = b"FAT "
        struct.pack_into("<I", fat, 4, fat_size)
        struct.pack_into("<I", fat, 8, n)
        for i, f in enumerate(self.files):
            x, y = self.fat_extra[i] if i < len(self.fat_extra) else (0, 0)
            struct.pack_into("<IIII", fat, 0x0C + 16 * i, offs_abs[i], len(f), x, y)

        fileblk_len = total - fbase
        fileblk = bytearray(fileblk_len)
        fileblk[0:4] = b"FILE"
        struct.pack_into("<I", fileblk, 4, fileblk_len)
        struct.pack_into("<I", fileblk, 8, n)
        for i, f in enumerate(self.files):
            r = offs_abs[i] - fbase
            fileblk[r:r + len(f)] = f

        out = bytearray(0x40)
        out[0:4] = b"SDAT"
        struct.pack_into("<HHIHH", out, 4, self.ver, self.block_size, total,
                         self.tail_u16[0], self.tail_u16[1])
        pos = 0x40
        for i, blk in enumerate((symb, info, bytes(fat), bytes(fileblk))):
            aligned = (pos + 3) & ~3  # 块按 4 字节对齐放置
            out += b"\x00" * (aligned - pos)
            struct.pack_into("<II", out, 0x10 + 8 * i, aligned, len(blk))
            out += blk
            pos = aligned + len(blk)
        assert len(out) == total, (len(out), total)
        return bytes(out)

    def _build_info(self):
        # 布局: [seq 数组][seq 记录][seqArc 数组][seqArc 记录]... 逐表交错（与原文件一致）
        out = bytearray(0x40)  # INFO 头 + 8 个表偏移 + 24 字节保留区，表从 0x40 开始
        out[0:4] = b"INFO"

        def emit(count_, recs, rec_stride):
            """写入 [count][offsets x count][records]，偏移在写入时才知道，先算好。"""
            tab = len(out)
            n = count_
            rec_start = tab + 4 + 4 * n
            offs_ = [rec_start + i * rec_stride for i in range(n)]
            head = bytearray(4 + 4 * n)
            struct.pack_into("<I", head, 0, n)
            for k, o in enumerate(offs_):
                struct.pack_into("<I", head, 4 + 4 * k, o)
            out.extend(head)
            out.extend(recs)
            return tab

        seq_recs = bytearray()
        for s in self.seqs:
            seq_recs += struct.pack("<IHBBBBH", s.file_id, s.bank, s.vol,
                                    s.ch_pr, s.pl_pr, s.player, s.pad)
        arc_recs = bytearray()
        for a in self.seq_arcs:
            arc_recs += struct.pack("<I", a)
        bank_recs = bytearray()
        for b in self.banks:
            bank_recs += struct.pack("<IHHHH", b.file_id, *b.wave_arcs)
        wa_recs = bytearray()
        for w in self.wave_arcs:
            wa_recs += struct.pack("<I", w)
        pl_recs = bytearray()
        pl_stride = len(self.players[0]) if self.players else 0
        for p in self.players:
            pl_recs += p

        tab_seq = emit(len(self.seqs), seq_recs, 12)
        tab_arc = emit(len(self.seq_arcs), arc_recs, 4)
        tab_bank = emit(len(self.banks), bank_recs, 12)
        tab_wa = emit(len(self.wave_arcs), wa_recs, 4)
        tab_pl = emit(len(self.players), pl_recs, pl_stride)
        tabs_extra = []
        for _ in range(3):
            tabs_extra.append(len(out))
            out += struct.pack("<I", 0)

        struct.pack_into("<I", out, 4, len(out))
        for i, t in enumerate((tab_seq, tab_arc, tab_bank, tab_wa, tab_pl, *tabs_extra)):
            struct.pack_into("<I", out, 8 + 4 * i, t)
        return bytes(out)
