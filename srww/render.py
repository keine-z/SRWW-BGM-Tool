# -*- coding: utf-8 -*-
"""SSEQ 预览渲染器：把游戏原始序列渲染成 PCM，用于试听识别原曲。

定位是"能听出是哪首曲子"的近似渲染：完整实现音符/程序/包络/速度/循环，
简化处理弯音、LFO、随机与变量指令。采样率取自波形记录本身。
"""
import struct
import numpy as np

from .wave import Swar, TYPE_ADPCM
from .bank import Bank, env_time
from .sseq import cmd_length, vlq_value

TICKS_PER_QUARTER = 0.8   # tick/秒 = tempo × 0.8（实机校准）


class Renderer:
    def __init__(self, sdat, render_rate=32768):
        self.sdat = sdat
        self.sr = render_rate
        self._wave_cache = {}
        self._swar_cache = {}
        self._bank_cache = {}

    # ---------- 资源加载 ----------

    def _swar(self, arc_id):
        if arc_id not in self._swar_cache:
            fid = self.sdat.wave_arcs[arc_id]
            self._swar_cache[arc_id] = Swar.parse(self.sdat.files[fid])
        return self._swar_cache[arc_id]

    def _wave(self, arc_id, wave_id):
        key = (arc_id, wave_id)
        if key not in self._wave_cache:
            rec = self._swar(arc_id).waves[wave_id]
            self._wave_cache[key] = (rec.decode().astype(np.float32) / 32768.0, rec)
        return self._wave_cache[key]

    def _bank(self, bank_id):
        if bank_id not in self._bank_cache:
            fid = self.sdat.banks[bank_id].file_id
            self._bank_cache[bank_id] = Bank.parse(self.sdat.files[fid])
        return self._bank_cache[bank_id]

    # ---------- 序列事件展开 ----------

    def _expand_track(self, cmds, pc, tempo, max_ticks, max_events):
        """解释一条轨道的指令流，返回事件列表。

        事件: dict(tick, dur, key, vel, prog, pan, vol, transpose, env)
        env = (attack, decay, sustain, release)
        本 ROM 变体: 音符 = key+vel u8+gate u8；0x80 wait = 1 字节参数。
        """
        events = []
        tick = 0.0
        program = 0
        pan = 64
        vol = 127
        transpose = 0
        env = (127, 127, 127, 100)
        notewait = False   # C7 gate→wait 耦合（出厂轨道普遍显式设置）
        loop_stack = []  # (pc_after_d4, remaining, base_tick, base_events)
        call_stack = []
        budget = max_events * 6
        while 0 <= pc < len(cmds) and len(events) < max_events:
            if tick > max_ticks:
                break
            budget -= 1
            if budget < 0:
                break
            op = cmds[pc]
            if op < 0x80:  # note-on: key, vel u8, gate VLQ
                vel_raw, n = vlq_value(cmds, pc + 1)
                gate, n2 = vlq_value(cmds, pc + 1 + n)
                key = op
                vel = min(vel_raw, 127)
                events.append(dict(tick=tick, dur=gate, key=key, vel=vel,
                                   prog=program, pan=pan, vol=vol,
                                   transpose=transpose, env=env))
                if notewait:      # C7 01: gate 同时推进轨道时间
                    tick += gate
                pc += 1 + n + n2
                continue
            if op == 0x80:  # wait: VLQ
                w, n = vlq_value(cmds, pc + 1)
                tick += w
                pc += 1 + n
                continue
            if op == 0x81:  # program: VLQ
                program, n = vlq_value(cmds, pc + 1)
                pc += 1 + n
                continue
            if op == 0xC7:  # notewait 开关
                notewait = bool(cmds[pc + 1] & 1)
            elif op == 0xC0:
                pan = cmds[pc + 1]
            elif op == 0xC1:
                vol = cmds[pc + 1]
            elif op == 0xD5:
                vol = min(vol, cmds[pc + 1])
            elif op == 0xC3:
                transpose = struct.unpack_from("<b", cmds, pc + 1)[0]
            elif op in (0xD0, 0xD1, 0xD2, 0xD3):
                env = list(env)
                env[op - 0xD0] = cmds[pc + 1]
                env = tuple(env)
            elif op == 0xD4:  # loop start
                cnt = cmds[pc + 1]
                loop_stack.append((pc + 2, cnt, tick, len(events)))
            elif op == 0xFC:  # loop end
                if loop_stack:
                    start_pc, cnt, base_tick, base_ev = loop_stack.pop()
                    if cnt == 0:
                        if tick - base_tick < max_ticks:
                            loop_stack.append((start_pc, 0, base_tick, base_ev))
                            pc = start_pc
                            continue
                    elif cnt > 1:
                        loop_stack.append((start_pc, cnt - 1, base_tick, base_ev))
                        pc = start_pc
                        continue
            elif op == 0x94:  # jump
                tgt = cmds[pc+1] | (cmds[pc+2] << 8) | (cmds[pc+3] << 16)
                if tgt == pc:
                    break  # 自跳转：轨道长音保持，事件采集结束
                pc = tgt
                continue
            elif op == 0x95:  # call
                if len(call_stack) < 12:
                    call_stack.append(pc + 4)
                    pc = cmds[pc+1] | (cmds[pc+2] << 8) | (cmds[pc+3] << 16)
                    continue
                pc += 4
                continue
            elif op == 0xFD:  # return
                if call_stack:
                    pc = call_stack.pop()
                    continue
                pc += 1
                continue
            elif op == 0xFF:
                break
            elif op == 0xFE:
                pass  # allocate：忽略
            # 其余指令（2/3 字节控制指令）按长度跳过
            pc += cmd_length(cmds, pc)
        return events

    def expand_seq(self, seq_idx, max_seconds=120.0):
        """展开整个序列（含 openTrack 分轨道）。返回 (事件列表, 时长秒)。"""
        seq = self.sdat.seqs[seq_idx]
        from .sseq import parse_sseq
        a32, cmds = parse_sseq(self.sdat.files[seq.file_id])
        tps = TICKS_PER_QUARTER * 120.0   # tick/秒 = tempo×0.8（实机校准）
        max_ticks = max_seconds * tps
        # 先扫 tempo（通常在主轨开头）
        tempo = 120
        pos = 0
        guard = 0
        while pos < len(cmds) and guard < 100000:
            guard += 1
            op = cmds[pos]
            if op == 0xE1:
                tempo = struct.unpack_from("<h", cmds, pos + 1)[0]
                break
            if op == 0x93:  # openTrack: op + track u8 + addr u24 = 5 字节
                pos += 5
                continue
            try:
                nxt = pos + cmd_length(cmds, pos)
            except (ValueError, IndexError):
                break
            if nxt <= pos:
                break
            pos = nxt
        tps = TICKS_PER_QUARTER * max(1, tempo)
        max_ticks = max_seconds * tps

        # 主轨 = 指令流本身；0x93 打开的轨道作为独立轨道再展开
        all_events = []
        main = self._expand_track(cmds, 0, tempo, max_ticks, 200000)
        all_events.extend(main)
        pos = 0
        guard = 0
        opened = set()
        while pos < len(cmds) and guard < 100000:
            guard += 1
            op = cmds[pos]
            if op == 0x93:
                trk = cmds[pos + 1]
                tgt = cmds[pos+2] | (cmds[pos+3] << 8) | (cmds[pos+4] << 16)
                if trk not in opened and 0 <= tgt < len(cmds):
                    opened.add(trk)
                    all_events.extend(self._expand_track(cmds, tgt, tempo, max_ticks, 200000))
                pos += 5
                continue
            try:
                nxt = pos + cmd_length(cmds, pos)
            except (ValueError, IndexError):
                break
            if nxt <= pos:
                break
            pos = nxt
        dur = max((e["tick"] + e["dur"]) for e in all_events) / tps if all_events else 0.0
        return all_events, dur, tps

    # ---------- 合成 ----------

    def render(self, seq_idx, max_seconds=120.0, progress=None):
        events, dur, tps = self.expand_seq(seq_idx, max_seconds)
        if not events:
            return np.zeros((1, 2), dtype=np.float32), 0.0
        total = int(min(dur + 2.0, max_seconds + 2.0) * self.sr) + 1
        buf = np.zeros((total, 2), dtype=np.float32)
        bank_id = self.sdat.seqs[seq_idx].bank
        bank = self._bank(bank_id)
        bank_was = self.sdat.banks[bank_id].wave_arcs
        seq_vol = self.sdat.seqs[seq_idx].vol / 127.0
        done = 0
        for ev in events:
            done += 1
            if progress and done % 512 == 0:
                progress(done, len(events))
            ni = bank.note_info_for(ev["prog"], ev["key"])
            if ni is None:
                continue
            if ni.arc >= len(bank_was) or bank_was[ni.arc] == 0xFFFF:
                continue
            try:
                wave, rec = self._wave(bank_was[ni.arc], ni.wave)
            except (IndexError, ValueError):
                continue
            if len(wave) < 2:
                continue
            pitch = 2.0 ** ((ev["key"] - ni.base_note + ev["transpose"]) / 12.0)
            ratio = rec.rate * pitch / self.sr
            start = int(ev["tick"] / tps * self.sr)
            gate_n = int(ev["dur"] / tps * self.sr)
            atk, dec, sus, rel = ev["env"]
            a_n = max(1, int(env_time(ni.attack, 0.10) * self.sr))
            d_n = max(0, int(env_time(ni.decay, 0.30) * self.sr))
            r_n = max(1, int(env_time(ni.release, 0.40) * self.sr))
            sus_l = (ni.sustain / 127.0) if ni.sustain else 0.0
            total_n = gate_n + r_n
            if start >= total:
                continue
            n = min(total_n, total - start)
            # 采样索引（含波形自身循环）
            idx = np.arange(n) * ratio
            if rec.loop and rec.loop_length > 0:
                ls, ll = rec.loop_start, rec.loop_length
                phase = idx.copy()
                over = phase >= (ls + ll)
                # 简化：进入循环区后按模长回卷
                phase[over] = ls + np.mod(phase[over] - ls, ll)
                idx = phase
            i0 = np.floor(idx).astype(np.int64)
            frac = (idx - i0).astype(np.float32)
            i0c = np.clip(i0, 0, len(wave) - 1)
            i1c = np.clip(i0 + 1, 0, len(wave) - 1)
            seg = wave[i0c] * (1 - frac) + wave[i1c] * frac
            # 包络
            env_n = np.ones(n, dtype=np.float32)
            na = min(a_n, n)
            if na:
                env_n[:na] *= np.linspace(0.0, 1.0, na, dtype=np.float32)
            if sus_l < 1.0 and d_n:
                nd = min(d_n, max(0, n - na))
                if nd:
                    env_n[na:na + nd] *= np.linspace(1.0, sus_l, nd, dtype=np.float32)
                if na + nd < n:
                    env_n[na + nd:] *= sus_l
            else:
                pass
            rel_start = gate_n
            nr = min(r_n, max(0, n - rel_start))
            if nr > 0:
                env_n[rel_start:rel_start + nr] *= np.linspace(1.0, 0.0, nr, dtype=np.float32)
            if rel_start + nr < n:
                env_n[rel_start + nr:] = 0.0
            amp = (ev["vel"] / 127.0) * (ev["vol"] / 127.0) * seq_vol
            p = ((ni.pan - 64) + (ev["pan"] - 64)) / 126.0
            p = max(-1.0, min(1.0, p))
            gl = np.cos((p + 1) * np.pi / 4)
            gr = np.sin((p + 1) * np.pi / 4)
            buf[start:start + n, 0] += seg * env_n * amp * gl
            buf[start:start + n, 1] += seg * env_n * amp * gr
        peak = np.max(np.abs(buf)) if len(buf) else 0.0
        if peak > 0.98:
            buf *= 0.98 / peak
        return buf, dur
