# -*- coding: utf-8 -*-
"""BGM 替换工具高层封装：ROM → SDAT → 曲目列表 → 导入/替换 → 写出新 ROM。"""
import base64
import io
import json
import os
import struct
import tempfile
import wave as wavemod

import numpy as np

from .ndsrom import NdsRom
from .sdat import Sdat
from .sseq import parse_sseq
from .bank import build_replacement_bank
from .wave import Swar, encode_wave, TYPE_ADPCM
from .render import Renderer
from . import audiotool


class Track:
    __slots__ = ("index", "name", "bank_id", "orig_vol", "imported", "opts", "wrote")

    def __init__(self, index, name, bank_id, orig_vol):
        self.index = index
        self.name = name
        self.bank_id = bank_id
        self.orig_vol = orig_vol
        self.imported = None  # ProcessedTrack
        self.opts = None      # dict
        self.wrote = ""


DEFAULT_OPTS = {
    "gain_db": 0.0,
    "normalize": False,
    "fade_out": 0.0,        # 音频末尾淡出（秒，烧入音频）
    "loop_start": 0.0,      # 循环起点（秒）
    "loop_end": -1.0,       # 循环终点（秒，-1=到末尾）
}


class BgmTool:
    def __init__(self):
        self.rom = None
        self.rom_path = ""
        self.sdat_fid = -1
        self.sdat = None
        self.renderer = None
        self.tracks = []
        self.settings = {
            "rate": 22050,
            "stereo": True,
            "adpcm": True,
            "release": 110,     # 停止淡出：音色库 release（越大越快）
            "note_len_guard": True,
        }
        self.project_path = ""

    # ---------- 打开 ----------

    def open(self, rom_path):
        data = open(rom_path, "rb").read()
        self.rom = NdsRom(data)
        self.rom_path = rom_path
        self.sdat_fid = self.rom.find_file_with_magic(b"SDAT")
        if self.sdat_fid < 0:
            raise ValueError("ROM 中未找到 SDAT 音频档案")
        self.sdat = Sdat.parse(self.rom.read(self.sdat_fid))
        self.renderer = Renderer(self.sdat)
        names = self._parse_symb_names()
        self.tracks = []
        for i, sq in enumerate(self.sdat.seqs):
            nm = names[i] if i < len(names) else ("SEQ_%03d" % i)
            self.tracks.append(Track(i, nm or ("SEQ_%03d" % i), sq.bank, sq.vol))
        # 尝试加载同名项目文件
        self.project_path = rom_path + ".bgmtool.json"
        if os.path.exists(self.project_path):
            try:
                self.load_project(self.project_path)
            except Exception:
                pass
        return len(self.tracks)

    def _parse_symb_names(self):
        raw = self.sdat.symb_raw
        if len(raw) < 0x50 or raw[0:4] != b"SYMB":
            return []
        tab = struct.unpack_from("<I", raw, 8)[0]
        count = struct.unpack_from("<I", raw, tab)[0]
        out = []
        for i in range(count):
            o = struct.unpack_from("<I", raw, tab + 4 + 4 * i)[0]
            if not o or o >= len(raw):
                out.append(None)
                continue
            e = raw.index(b"\0", o)
            out.append(raw[o:e].decode("utf-8", "replace"))
        return out

    # ---------- 项目持久化 ----------

    def save_project(self):
        obj = {
            "rom": os.path.basename(self.rom_path),
            "settings": self.settings,
            "names": {str(t.index): t.name for t in self.tracks},
            "tracks": {},
        }
        for t in self.tracks:
            if t.imported is not None:
                obj["tracks"][str(t.index)] = {
                    "opts": t.opts,
                    "source": t.imported.source,
                }
        with open(self.project_path, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)

    def load_project(self, path, reimport=True):
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
        self.settings.update(obj.get("settings", {}))
        names = obj.get("names", {})
        for t in self.tracks:
            if str(t.index) in names:
                t.name = names[str(t.index)]
        self.project_path = path
        if reimport:
            for k, v in obj.get("tracks", {}).items():
                idx = int(k)
                src = v.get("source", "")
                if idx < len(self.tracks) and src and os.path.exists(src):
                    try:
                        self.import_track(idx, src, v.get("opts"))
                    except Exception:
                        pass

    # ---------- 试听 ----------

    def preview_original(self, idx, max_seconds=150, progress=None):
        pcm, dur = self.renderer.render(idx, max_seconds, progress)
        return self._pcm_to_wav_bytes(pcm, self.renderer.sr)

    def preview_replacement(self, idx):
        t = self.tracks[idx]
        pt = t.imported
        if pt is None:
            raise ValueError("该曲目尚未导入音乐")
        n = len(pt.left)
        buf = np.zeros((n, 2), dtype=np.float32)
        buf[:, 0] = pt.left / 32768.0
        if pt.right is not None:
            buf[:, 1] = pt.right / 32768.0
        else:
            buf[:, 1] = buf[:, 0]
        return self._pcm_to_wav_bytes(buf, pt.rate)

    @staticmethod
    def _pcm_to_wav_bytes(pcm, sr):
        pcm16 = np.clip(pcm * 32767.0, -32768, 32767).astype("<i2")
        bio = io.BytesIO()
        w = wavemod.open(bio, "wb")
        try:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(pcm16.tobytes())
        finally:
            w.close()
        return bio.getvalue()

    # ---------- 导入 ----------

    def import_track(self, idx, path, opts=None, progress=None):
        o = dict(DEFAULT_OPTS)
        if opts:
            o.update(opts)
        pt = audiotool.process_audio(
            path, rate=self.settings["rate"], stereo=self.settings["stereo"],
            gain_db=o["gain_db"], normalize_on=o["normalize"],
            fade_out_sec=o["fade_out"], loop_start_sec=o["loop_start"],
            loop_end_sec=o["loop_end"], progress=progress)
        self.tracks[idx].imported = pt
        self.tracks[idx].opts = o
        return pt

    def clear_track(self, idx):
        self.tracks[idx].imported = None
        self.tracks[idx].opts = None

    # ---------- 写出 ----------

    # 声音堆栈预算：实测 ≤161KB 单波形可正常发声，330KB 起杂音；2 波形 166KB 验证可用。
    WAVE_BUDGET = 160 * 1024

    def build_rom(self, progress=None):
        """应用所有导入并返回新 ROM 字节。"""
        sdat = self.sdat
        rate = self.settings["rate"]
        stereo = self.settings["stereo"]
        adpcm = self.settings["adpcm"]
        release = self.settings["release"] & 0x7F
        # 记录 waveArc 被哪些 bank 引用（决定覆盖还是新增）
        wa_users = {}
        for bi, b in enumerate(sdat.banks):
            for w in b.wave_arcs:
                if w != 0xFFFF:
                    wa_users.setdefault(w, []).append(bi)
        bank_users = {}
        for si, sq in enumerate(sdat.seqs):
            bank_users.setdefault(sq.bank, []).append(si)

        n = len(self.tracks)
        for t in self.tracks:
            if t.imported is None:
                continue
            if progress:
                progress(t.index / max(1, n), "写入 %s" % t.name)
            pt = t.imported
            # 当前实机验证有效的形态 = 单轨单声道 + 中央声像；立体声双轨声像会静音，暂不使用
            n_waves = 1
            mix = (pt.left.astype(np.float32) + (pt.right.astype(np.float32)
                   if pt.right is not None else 0)) * 0.5
            left = np.asarray(np.clip(mix, -32768, 32767), dtype=np.int16)
            right = None
            max_samples = (self.WAVE_BUDGET // n_waves) * 2  # ADPCM ≈ 0.5 字节/样本
            loop_s, loop_e = pt.loop_start, pt.loop_end
            trim_note = ""
            if len(left) > max_samples:
                # 超出堆栈预算：只保留用户设定的循环区间（游戏 BGM 本就循环播放）
                start = max(0, int(loop_s))
                end = int(loop_e) if loop_e > start else len(left)
                if end - start > max_samples:
                    end = start + max_samples
                # 两端对齐到零交叉，减少循环接缝爆音
                def snap(v, lo, hi, forward):
                    v = max(lo, min(hi - 2, v))
                    for d in range(0, 4000):
                        i = v + d if forward else v - d
                        if lo <= i < hi - 1 and (left[i] >= 0) != (left[i + 1] >= 0):
                            return i
                    return v
                start = snap(start, 0, len(left) - 2, True)
                end = snap(end, start + 2, len(left), False)
                left = left[start:end]
                if right is not None:
                    right = right[start:end]
                loop_s, loop_e = 0, -1  # 截出的段整体循环
                trim_note = "（超预算，已截取循环段 %.1f~%.1f 秒）" % (
                    start / rate, end / rate)
            waves = [left]
            if n_waves == 2:
                waves.append(right)
            records = [encode_wave(w, pt.rate, loop_s, loop_e, use_adpcm=adpcm)
                       for w in waves]
            swar = Swar(records).serialize()
            pans = [0, 127] if n_waves == 2 else [64]
            bank = build_replacement_bank(n_waves, release, pans=pans, base_note=60)
            seq = None  # 旧流程已弃用（由 sustain 引擎替代）

            seqinfo = sdat.seqs[t.index]
            binfo = sdat.banks[seqinfo.bank]
            solo_seq = len(bank_users.get(seqinfo.bank, [])) == 1
            # 库引用的波形档里，仅被本库引用的才可安全覆盖
            own_wa = [w for w in binfo.wave_arcs
                      if w != 0xFFFF and len(wa_users.get(w, [])) == 1]
            if solo_seq and own_wa:
                wa = own_wa[0]
                # 序列、音色库、波形档三个文件全部原位覆盖（不改动 INFO 表）。
                # 同时把该库的波形档列表精简为只含我们的档——原乐器已删除，
                # 共享档（可能数百 KB）不必再随曲加载，避免声音堆栈溢出。
                binfo.wave_arcs = [wa, 0xFFFF, 0xFFFF, 0xFFFF]
                bank = self._repoint_bank(bank, 0)
                sdat.set_file(seqinfo.file_id, seq)
                sdat.set_file(binfo.file_id, bank)
                sdat.set_file(sdat.wave_arcs[wa], swar)
                t.wrote = "原位覆盖(库#%d 波形档#%d)%s" % (seqinfo.bank, wa, trim_note)
            else:
                wa_id = sdat.add_wavearc(swar)
                bank_id = sdat.add_bank(bank, [wa_id])
                sdat.set_seq_bank(t.index, bank_id)
                sdat.set_file(seqinfo.file_id, seq)
                t.wrote = "新增音色库#%d 波形档#%d%s" % (bank_id, wa_id, trim_note)
        if progress:
            progress(0.98, "重建 SDAT …")
        new_sdat = sdat.serialize()
        if progress:
            progress(0.99, "重建 ROM …")
        return self.rom.rebuild({self.sdat_fid: new_sdat})

    @staticmethod
    def _repoint_bank(bank_bytes, arc_idx):
        """把替换音色库中全部 NoteInfo 的 arc 字段改为指定波形档序号。"""
        out = bytearray(bank_bytes)
        count = struct.unpack_from("<I", out, 0x38)[0]
        for i in range(count):
            t = out[0x3C + 4 * i]
            off = struct.unpack_from("<H", out, 0x3C + 4 * i + 1)[0]
            if t == 1 and off:
                struct.pack_into("<H", out, off + 2, arc_idx)
        return bytes(out)

    def save_rom(self, out_path, progress=None):
        data = self.build_rom(progress)
        with open(out_path, "wb") as f:
            f.write(data)
        self.save_project()
        return len(data)

    # ---------- 信息 ----------

    def track_summary(self, idx):
        t = self.tracks[idx]
        d = {"index": idx, "name": t.name, "bank": t.bank_id, "vol": t.orig_vol,
             "imported": False}
        if t.imported is not None:
            d.update({
                "imported": True,
                "source": os.path.basename(t.imported.source),
                "duration": t.imported.duration,
                "est_kb": t.imported.est_bytes(self.settings["adpcm"]) // 1024,
                "loop_start": t.imported.loop_start / t.imported.rate,
                "loop_end": (t.imported.loop_end / t.imported.rate
                             if t.imported.loop_end >= 0 else -1),
            })
        return d
