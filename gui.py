# -*- coding: utf-8 -*-
"""超级机器大战W BGM 替换工具 - 图形界面（布局参照 ggworld_bgm_tool）"""
import json
import os
import queue
import shutil
import tempfile
import threading
import time
import traceback
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import winsound

from srww.tool import BgmTool
from srww import strm_build as strm
from srww import strm_layout as strml

APP_TITLE = "超级机器大战W BGM 替换工具 v2（流式）"
STREAM_RATES = tuple(str(r) for r in strm.RATE_CHOICES)
VOLS = ("0 dB", "+3 dB", "-3 dB", "+6 dB", "-6 dB", "-9 dB", "-12 dB")
HINT_STREAM = ("音质只受卡带容量限制：32kHz 约 0.9MB/分钟，44.1kHz 约 1.3MB/分钟"
               "　采样率可直接输入 %d-%d，实际值会为对齐块边界微调"
               % (strm.MIN_RATE, strm.MAX_RATE))


def _vol_db(label):
    try:
        return float(str(label).replace("dB", "").strip())
    except ValueError:
        return 0.0


def _fmt_vol(db):
    return ("%+d dB" % round(db)) if db else "0 dB"


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1240x760")
        self.tool = BgmTool()
        self.q = queue.Queue()
        self.busy = False
        self.specs = {}            # seq_idx -> StreamSpec
        self._tmp_files = []
        self._build_ui()
        self.after(100, self._pump)
        self.log("流程：选择 ROM → 加载 → 选中曲目 → 导入音频 → 调设置 → 试听 → ② 写入。")
        self.log("本版仅保留流式引擎（65536 样本/块，接缝静音垫 + 淡变）。")

    # ---------------------------------------------------------------- UI

    def _build_ui(self):
        top = ttk.Frame(self, padding=8)
        top.pack(fill="x")
        ttk.Label(top, text="ROM：").pack(side="left")
        self.var_path = tk.StringVar()
        ttk.Entry(top, textvariable=self.var_path, width=64).pack(
            side="left", padx=4, fill="x", expand=True)
        ttk.Button(top, text="选择…", command=self._pick).pack(side="left")
        ttk.Button(top, text="加载", command=self._load).pack(side="left", padx=4)
        self.lbl_info = ttk.Label(self, text="未加载", foreground="#666",
                                  wraplength=1200, justify="left")
        self.lbl_info.pack(fill="x", padx=10)

        # 曲目表
        box = ttk.Frame(self, padding=(8, 4))
        box.pack(fill="both", expand=True)
        cols = ("no", "name", "vol", "slot", "file", "mode", "qual", "loop", "vol2")
        self.tree = ttk.Treeview(box, columns=cols, show="headings",
                                 selectmode="extended")
        for c, w, t in (("no", 44, "#"), ("name", 170, "曲目（双击改名）"),
                        ("vol", 56, "原音量"), ("slot", 90, "游戏槽位"),
                        ("file", 190, "替换音频"),
                        ("mode", 84, "模式"), ("qual", 96, "音质（双击单设）"),
                        ("loop", 76, "循环"), ("vol2", 88, "音量（双击单设）")):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w,
                             anchor="w" if c in ("name", "file") else "center")
        vs = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vs.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vs.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", self._on_double)
        self.tree.bind("<Delete>", lambda _e: self._clear_sel())
        self.tree.tag_configure("replaced", background="#e3f2e3")

        # 设置
        st = ttk.LabelFrame(self, text="替换设置（应用到选中曲目；「应用到全部」= 所有已导入）",
                            padding=6)
        st.pack(fill="x", padx=8)
        r1 = ttk.Frame(st)
        r1.pack(fill="x")
        r2 = ttk.Frame(st)
        r2.pack(fill="x", pady=(5, 0))
        ttk.Label(r1, text="循环起点：").pack(side="left")
        self.var_loop_from = tk.StringVar(value="0")
        ttk.Spinbox(r1, from_=0.0, to=600.0, increment=1.0, width=6,
                    textvariable=self.var_loop_from).pack(side="left")
        ttk.Label(r1, text="秒（0=整曲从头循环）",
                  foreground="#999").pack(side="left")
        self.lbl_rate = ttk.Label(r1, text="采样率：")
        self.lbl_rate.pack(side="left", padx=(12, 0))
        self.var_rate = tk.StringVar(value=str(strm.DEFAULT_RATE))
        self.cmb_rate = ttk.Combobox(r1, textvariable=self.var_rate, width=8,
                                     values=STREAM_RATES)   # 可输入自定义值
        self.cmb_rate.pack(side="left")
        ttk.Label(r1, text="音量：").pack(side="left", padx=(12, 0))
        self.var_vol = tk.StringVar(value=VOLS[0])
        ttk.Combobox(r1, textvariable=self.var_vol, width=8, state="readonly",
                     values=VOLS).pack(side="left")

        self.var_norm = tk.BooleanVar(value=True)
        ttk.Checkbutton(r2, text="响度归一（拉满响度，限幅不破音）",
                        variable=self.var_norm).pack(side="left")
        self.var_eq = tk.BooleanVar(value=True)
        ttk.Checkbutton(r2, text="响度均衡（平滑电平，消除忽大忽小）",
                        variable=self.var_eq).pack(side="left", padx=(12, 0))
        self.var_fade = tk.BooleanVar(value=True)
        ttk.Checkbutton(r2, text="末尾淡出", variable=self.var_fade).pack(
            side="left", padx=(12, 0))
        self.var_fade_sec = tk.StringVar(value="3")
        ttk.Spinbox(r2, from_=0.5, to=10.0, increment=0.5, width=4,
                    textvariable=self.var_fade_sec).pack(side="left")
        ttk.Label(r2, text="秒").pack(side="left")
        self.lbl_hint = ttk.Label(r2, foreground="#666", text=HINT_STREAM)
        self.lbl_hint.pack(side="left", padx=(12, 0))
        ttk.Button(r2, text="应用到全部", command=self._apply_settings).pack(
            side="left", padx=12)

        # 操作
        act = ttk.Frame(self, padding=8)
        act.pack(fill="x")
        ttk.Button(act, text="▶ 试听原曲", command=lambda: self._play(False)).pack(side="left")
        ttk.Button(act, text="▶ 试听替换后", command=lambda: self._play(True)).pack(
            side="left", padx=2)
        ttk.Button(act, text="■ 停止", command=self._stop).pack(side="left", padx=(2, 10))
        ttk.Button(act, text="导入音频…", command=self._import).pack(side="left")
        ttk.Button(act, text="✎ 改曲名", command=self._rename_sel).pack(side="left", padx=4)
        ttk.Button(act, text="清除所选项", command=self._clear_sel).pack(side="left")
        ttk.Button(act, text="导出曲名表", command=self._export_names).pack(
            side="left", padx=(4, 0))
        ttk.Separator(act, orient="vertical").pack(side="left", fill="y", padx=8)
        ttk.Button(act, text="保存方案…", command=self._export_config).pack(side="left")
        ttk.Button(act, text="载入方案…", command=self._import_config).pack(
            side="left", padx=4)
        ttk.Button(act, text="清空全部设置", command=self._reset_config).pack(side="left")
        ttk.Separator(act, orient="vertical").pack(side="left", fill="y", padx=10)
        self.btn_backup = ttk.Button(act, text="① 备份原始数据",
                                     command=self._backup, state=tk.DISABLED)
        self.btn_backup.pack(side="left")
        self.btn_run = ttk.Button(act, text="② 生成并写入 ROM",
                                  command=self._run, state=tk.DISABLED)
        self.btn_run.pack(side="left", padx=4)
        self.prog = ttk.Progressbar(act, length=150, mode="determinate")
        self.prog.pack(side="left", padx=10)
        self.lbl_status = ttk.Label(act, text="就绪", foreground="#444",
                                    width=30, anchor="w")
        self.lbl_status.pack(side="left", padx=4)

        # 日志
        lg = ttk.LabelFrame(self, text="日志", padding=4)
        lg.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.txt = tk.Text(lg, height=8, wrap="word", state="disabled",
                           font=("Microsoft YaHei", 9))
        sb = ttk.Scrollbar(lg, command=self.txt.yview)
        self.txt.configure(yscrollcommand=sb.set)
        self.txt.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

    @staticmethod
    def _spec_from_json(d):
        # 旧方案文件里的链式条目没有 hw_rate，v2 不再支持，调用方跳过
        if "hw_rate" in d:
            return strm.StreamSpec.from_json(d)
        return None

    # ------------------------------------------------------------- 基础方法

    def log(self, msg):
        self.txt.configure(state="normal")
        self.txt.insert("end", msg + "\n")
        self.txt.see("end")
        self.txt.configure(state="disabled")

    def _status(self, s):
        self.lbl_status.configure(text=s)

    def _pump(self):
        try:
            while True:
                item = self.q.get_nowait()
                k = item[0]
                if k == "log":
                    self.log(item[1])
                elif k == "status":
                    self._status(item[1])
                elif k == "progress":
                    self.prog["value"] = item[1] * 100
                elif k == "done":
                    self.busy = False
                    if item[1]:
                        item[1]()
                elif k == "error":
                    self.busy = False
                    self._status("错误")
                    self.log("错误：%s" % item[1])
                    messagebox.showerror(APP_TITLE, item[1])
        except queue.Empty:
            pass
        self.after(80, self._pump)

    def _bg(self, fn, on_done=None):
        if self.busy:
            messagebox.showinfo(APP_TITLE, "有任务正在进行。")
            return
        self.busy = True

        def work():
            try:
                fn()
                self.q.put(("done", on_done))
            except Exception as e:
                self.q.put(("error", "%s\n%s" % (e, traceback.format_exc(limit=3))))
        threading.Thread(target=work, daemon=True).start()

    def _sel(self):
        return [int(self.tree.item(i, "values")[0]) for i in self.tree.selection()]

    # ------------------------------------------------------------ 打开/加载

    def _pick(self):
        p = filedialog.askopenfilename(title="选择 NDS ROM",
                                       filetypes=[("NDS ROM", "*.nds"), ("所有文件", "*.*")])
        if p:
            self.var_path.set(p)

    def _load(self):
        path = self.var_path.get().strip()
        if not path or not os.path.exists(path):
            messagebox.showerror(APP_TITLE, "请先选择有效的 ROM 文件。")
            return

        def work():
            self.q.put(("status", "加载中…"))
            n = self.tool.open(path)
            self.specs = {}
            self._load_project(path)
            self.q.put(("log", "已加载：%s（%d 首 BGM）" % (os.path.basename(path), n)))
            self.q.put(("status", "已加载"))
        self._bg(work, self._refresh)

    def _refresh(self, *_a):
        self.tree.delete(*self.tree.get_children())
        for t in self.tool.tracks:
            sp = self.specs.get(t.index)
            if sp:
                vals = [t.index, t.name, t.orig_vol,
                        self._slot_label(t.index), os.path.basename(sp.source),
                        "流式", "%.0fHz" % sp.hw_rate,
                        "%.1f秒" % (sp.body_chunks * strml.CHUNK_SAMPLES / sp.hw_rate),
                        _fmt_vol(sp.gain_db)]
            else:
                vals = [t.index, t.name, t.orig_vol, self._slot_label(t.index),
                        "", "", "", "", ""]
            self.tree.insert("", "end", iid=str(t.index), values=vals,
                             tags=("replaced",) if sp else ())
        on = bool(self.tool.rom)
        self.btn_backup.configure(state=tk.NORMAL if on else tk.DISABLED)
        self.btn_run.configure(
            state=tk.NORMAL if (on and self.specs) else tk.DISABLED)
        if on:
            eng = ("流式STRM 65536样本/块 / 音质只受卡带容量限制"
                   if self.specs else "待导入")
            self.lbl_info.configure(
                text="已加载 %s · %d 首 · 引擎：%s / 主界面=槽46 战斗=槽33"
                     % (os.path.basename(self.tool.rom_path),
                        len(self.tool.tracks), eng))

    @staticmethod
    def _slot_label(idx):
        if idx == 45:
            return "主界面"
        if idx == 32:
            return "战斗曲"
        return "SEQ_SR%02d" % (idx + 1)

    # ------------------------------------------------------------- 项目/方案

    def _project_path(self):
        return self.tool.rom_path + ".bgmtool2.json" if self.tool.rom_path else ""

    def _load_project(self, rom_path):
        p = rom_path + ".bgmtool2.json"
        if not os.path.exists(p):
            return
        try:
            data = json.load(open(p, encoding="utf-8"))
            n_old = 0
            for d in data.get("specs", []):
                sp = self._spec_from_json(d)
                if sp is None:
                    n_old += 1
                    continue
                if (0 <= sp.seq_idx < len(self.tool.tracks)
                        and os.path.exists(sp.source)):
                    self.specs[sp.seq_idx] = sp
            if self.specs:
                self.q.put(("log", "已恢复 %d 条导入记录（%s）" % (len(self.specs), p)))
            if n_old:
                self.q.put(("log", "跳过 %d 条旧链式记录——v2 已移除链式引擎。" % n_old))
        except Exception:
            pass

    def _save_project(self):
        if not self.tool.rom_path:
            return
        try:
            data = {"specs": [self.specs[k].to_json() for k in sorted(self.specs)],
                    "names": [t.name for t in self.tool.tracks]}
            json.dump(data, open(self._project_path(), "w", encoding="utf-8"),
                      ensure_ascii=False, indent=1)
        except Exception as e:
            self.log("项目保存失败：%s" % e)

    def _export_config(self):
        if not self.specs:
            messagebox.showinfo(APP_TITLE, "当前没有已导入的设置可保存。")
            return
        path = filedialog.asksaveasfilename(
            title="保存方案", defaultextension=".json", initialfile="BGM方案.json",
            filetypes=[("方案 JSON", "*.json")])
        if not path:
            return
        data = {"specs": [self.specs[k].to_json() for k in sorted(self.specs)],
                "names": [t.name for t in self.tool.tracks],
                "settings": {"rate": self.var_rate.get(),
                             "vol": self.var_vol.get(),
                             "norm": self.var_norm.get(),
                             "eq": self.var_eq.get(),
                             "fade": self.var_fade.get(),
                             "fade_sec": self.var_fade_sec.get(),
                             "loop_from": self.var_loop_from.get()}}
        json.dump(data, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        self.log("方案已保存：%s（%d 首）" % (path, len(self.specs)))

    def _import_config(self):
        if not self.tool.rom:
            messagebox.showinfo(APP_TITLE, "请先加载 ROM。")
            return
        path = filedialog.askopenfilename(title="载入方案",
                                          filetypes=[("方案 JSON", "*.json")])
        if not path:
            return
        try:
            data = json.load(open(path, encoding="utf-8"))
        except Exception as e:
            messagebox.showerror(APP_TITLE, "方案文件无法读取：%s" % e)
            return
        names = data.get("names")
        if names:
            for i, nm in enumerate(names[:len(self.tool.tracks)]):
                if nm:
                    self.tool.tracks[i].name = nm
        n_ok = n_skip = 0
        for d in data.get("specs", []):
            sp = self._spec_from_json(d)
            if sp is None:
                n_skip += 1
                continue
            if 0 <= sp.seq_idx < len(self.tool.tracks) and os.path.exists(sp.source):
                self.specs[sp.seq_idx] = sp
                n_ok += 1
            else:
                n_skip += 1
        s = data.get("settings", {})
        if s.get("rate"):
            self.var_rate.set(s["rate"])
        if s.get("vol"):
            self.var_vol.set(s["vol"])
        if "norm" in s:
            self.var_norm.set(bool(s["norm"]))
        if "eq" in s:
            self.var_eq.set(bool(s["eq"]))
        if "fade" in s:
            self.var_fade.set(bool(s["fade"]))
        if s.get("fade_sec"):
            self.var_fade_sec.set(str(s["fade_sec"]))
        if s.get("loop_from"):
            self.var_loop_from.set(str(s["loop_from"]))
        self.log("方案已载入：%d 首%s" % (
            n_ok, ("，%d 条因音频文件不存在跳过" % n_skip) if n_skip else ""))
        self._refresh()

    def _reset_config(self):
        if self.specs and not messagebox.askyesno(APP_TITLE, "清空全部导入设置？"):
            return
        self.specs = {}
        self._refresh()
        self._save_project()
        self.log("已清空全部设置。")

    # ---------------------------------------------------------------- 导入

    def _parse_rate(self):
        v = str(self.var_rate.get()).strip()
        try:
            r = int(float(v))
        except ValueError:
            return strm.DEFAULT_RATE
        return max(strm.MIN_RATE, min(strm.MAX_RATE, r))

    def _parse_loop_from(self):
        try:
            return max(0.0, float(self.var_loop_from.get()))
        except ValueError:
            return 0.0

    def _parse_fade(self):
        if not self.var_fade.get():
            return 0.0
        try:
            return max(0.0, min(30.0, float(self.var_fade_sec.get())))
        except ValueError:
            return 3.0

    def _stream_kwargs(self):
        return dict(rate=self._parse_rate(),
                    gain_db=_vol_db(self.var_vol.get()),
                    normalize=self.var_norm.get(),
                    eq=self.var_eq.get(),
                    loop_from=self._parse_loop_from(),
                    loop_end=-1.0,
                    fade_out=self._parse_fade())

    def _import(self):
        sel = self._sel()
        if not sel:
            messagebox.showinfo(APP_TITLE, "请先选择曲目（可多选，按顺序对应多个文件）。")
            return
        paths = filedialog.askopenfilenames(
            title="选择音频文件（多选时按列表顺序对应）",
            filetypes=[("音频", "*.mp3 *.wav *.ogg *.flac"), ("所有文件", "*.*")])
        if not paths:
            return
        if len(paths) > len(sel):
            paths = paths[:len(sel)]
            self.log("提示：文件多于选中曲目，多余忽略。")
        jobs = list(zip(sel, paths))
        bad = [i + 1 for i in sel if i >= strml.SONGTAB_COUNT]
        if bad:
            messagebox.showerror(
                APP_TITLE, "曲目表只有 %d 个槽位，槽 %s 超出范围。"
                % (strml.SONGTAB_COUNT, "、".join(str(b) for b in bad)))
            return
        kw = self._stream_kwargs()

        def work():
            for k, (idx, path) in enumerate(jobs):
                self.q.put(("status", "导入 %d/%d" % (k + 1, len(jobs))))
                self.q.put(("log", "导入 → %s：%s" % (
                    self.tool.tracks[idx].name, os.path.basename(path))))
                sp = strm.analyze(strm.StreamSpec(idx, path, **kw))
                self.specs[idx] = sp
                self.q.put(("log", "  流式 · %.0fHz · %d块=%.1f秒 · 循环起点%.2f秒 · %.2fMB"
                            % (sp.hw_rate, sp.total,
                               sp.total * strml.CHUNK_SAMPLES / sp.hw_rate,
                               sp.split_sec, sp.stream_bytes / 1048576.0)))
                self.q.put(("progress", (k + 1) / len(jobs)))
            self.q.put(("status", "导入完成"))
        self._bg(work, lambda: (self._refresh(), self._save_project()))

    def _apply_settings(self):
        """把当前设置重新应用到所有已导入曲目。"""
        if not self.specs:
            messagebox.showinfo(APP_TITLE, "没有已导入的曲目。")
            return
        bad = [i + 1 for i in sorted(self.specs) if i >= strml.SONGTAB_COUNT]
        if bad:
            messagebox.showerror(
                APP_TITLE, "曲目表只有 %d 个槽位，槽 %s 超出范围。"
                % (strml.SONGTAB_COUNT, "、".join(str(b) for b in bad)))
            return
        kw = self._stream_kwargs()

        def work():
            for k, idx in enumerate(sorted(self.specs)):
                sp = self.specs[idx]
                self.q.put(("status", "重设 %d/%d" % (k + 1, len(self.specs))))
                new = strm.analyze(strm.StreamSpec(idx, sp.source, **kw))
                self.specs[idx] = new
                self.q.put(("log", "槽%02d → 流式 %.0fHz %d块=%.1f秒 循环起点%.2f秒"
                            % (idx + 1, new.hw_rate, new.total,
                               new.total * strml.CHUNK_SAMPLES / new.hw_rate,
                               new.split_sec)))
                self.q.put(("progress", (k + 1) / len(self.specs)))
        self._bg(work, lambda: (self._refresh(), self._save_project()))

    def _clear_sel(self):
        sel = self._sel()
        if not sel:
            return
        for idx in sel:
            self.specs.pop(idx, None)
        self._refresh()
        self._save_project()
        self.log("已清除 %d 项。" % len(sel))

    # ---------------------------------------------------------------- 试听

    def _play_wav(self, data, loop=False):
        self._stop()
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        with open(path, "wb") as f:
            f.write(data)
        self._tmp_files.append(path)
        flags = winsound.SND_FILENAME | winsound.SND_ASYNC
        if loop:
            flags |= winsound.SND_LOOP
        winsound.PlaySound(path, flags)

    def _stop(self):
        winsound.PlaySound(None, winsound.SND_PURGE)

    def _play(self, replaced):
        sel = self._sel()
        if len(sel) != 1:
            messagebox.showinfo(APP_TITLE, "请选择一首曲目。")
            return
        idx = sel[0]
        if replaced and idx not in self.specs:
            messagebox.showinfo(APP_TITLE, "该曲目尚未导入音频。")
            return
        t = self.tool.tracks[idx]

        def work():
            self.q.put(("status", "渲染中…"))
            loop = False
            if replaced:
                sp = self.specs[idx]
                data = strm.preview_wav_bytes(sp)
                self.q.put(("log", "试听流式替换：前奏 %.2f 秒 + 循环区一遍，共 %.1f 秒。"
                            % (sp.split_sec,
                               sp.total * strml.CHUNK_SAMPLES / sp.hw_rate)))
            else:
                def prog(a, b):
                    self.q.put(("progress", a / max(1, b)))
                data = self.tool.preview_original(idx, max_seconds=150, progress=prog)
            self._play_wav(data, loop=loop)
            self.q.put(("status", "试听中"))
        self._bg(work)

    # ------------------------------------------------------------ 写入/备份

    def _backup(self):
        if not self.tool.rom_path:
            return
        bdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backups")
        os.makedirs(bdir, exist_ok=True)
        name = os.path.splitext(os.path.basename(self.tool.rom_path))[0]
        dst = os.path.join(bdir, "%s_%s.nds" % (name, time.strftime("%Y%m%d_%H%M%S")))
        shutil.copy2(self.tool.rom_path, dst)
        self.log("① 已备份原始 ROM → %s" % dst)

    def _run(self):
        if not self.specs:
            messagebox.showinfo(APP_TITLE, "还没有导入任何音乐。")
            return
        specs = [self.specs[k] for k in sorted(self.specs)]
        base = os.path.splitext(self.tool.rom_path)[0]
        path = filedialog.asksaveasfilename(
            title="生成并写入 ROM",
            initialfile=os.path.basename(base + "_BGM流式替换.nds"),
            defaultextension=".nds", filetypes=[("NDS ROM", "*.nds")])
        if not path:
            return

        # 容量护栏：预测替换数据的 SDAT 终点/新文件大小是否越过卡带容量边界
        # （NDS 卡带官方上限即头部 deviceSize 标称值；L 的 128MB 卡在 SDAT 后
        #   只有约 8.3MB 余量，超出的波形档在真机/多数环境会无声）
        card = 0x20000 << self.tool.rom.data[0x14]
        rom = self.tool.rom
        growth = sum(sp.stream_bytes for sp in specs)
        # blob 追加在 arm7.bin 末尾，SDAT 及其后所有文件整体后移这个对齐量
        shift = (strml.BLOB_SIZE + 0x1FF) & ~0x1FF
        tip = "建议：删掉几首、或降低采样率、或把「循环起点」往后挪以缩短循环区。"
        sdat_end = (rom.fat[self.tool.sdat_fid][0] + shift
                    + rom.file_size(self.tool.sdat_fid) + growth)
        old_end = max(e for _, e in rom.fat) + shift
        tail_total = sum(rom.file_size(i) for i in range(rom.file_count)
                         if i != self.tool.sdat_fid
                         and rom.fat[i][0] >= rom.fat[self.tool.sdat_fid][1]
                         and rom.fat[i][1] > rom.fat[i][0])
        # 文件大小：增长装进内部空隙时不变；SDAT 越过原数据尾才连尾文件一起外推
        file_end = (sdat_end + tail_total) if sdat_end > old_end else old_end
        warns = []
        if sdat_end > card:
            over = sdat_end - card
            warns.append(
                "本次替换预计把约 %.1fMB 数据推过卡带容量边界（%dMB 卡）：\n"
                "越界的曲目波形会落在卡带无法寻址的区域——真机会无声甚至出错。\n"
                "%s\n（预计越界约 %.1fMB）"
                % (over / 1048576.0, card >> 20, tip, over / 1048576.0))
        if file_end > card:
            warns.append("新 ROM 文件将超过 %dMB（约 %.1fMB）——真机卡带无法使用。"
                         % (card >> 20, file_end / 1048576.0))
        pad = False
        if warns:
            choice = messagebox.askyesnocancel(
                APP_TITLE, "\n\n".join(warns) + "\n\n"
                "是 = 生成「填充到 2 的幂」版（把 ROM 补齐到下一个 2 的幂容量并同步"
                "容量标记，越界波形即可寻址；模拟器/烧录卡实验用法，真机无此容量卡带）\n"
                "否 = 照常生成（越界部分无法寻址，真机会无声）\n"
                "取消 = 放弃本次生成")
            if choice is None:
                return
            pad = choice
            if pad:
                self.log("已选填充模式：新 ROM 将补齐到 2 的幂容量（真机不可用）。")

        def work():
            self.q.put(("status", "写入中…"))
            self.q.put(("log", "正在写入 %d 首流式替换…" % len(specs)))

            def prog(f, msg=""):
                self.q.put(("progress", f))
                if msg:
                    self.q.put(("status", msg))
            size, info = strm.build_rom(self.tool.rom_path, specs, path, prog,
                                        pad=pad)
            for line in info:
                self.q.put(("log", "  " + line))
            self.q.put(("log", "完成：%s（%.1fMB）" % (path, size / 1048576)))
            self.q.put(("status", "写入完成"))
        self._bg(work, lambda: (self._refresh(), self._save_project()))

    # ---------------------------------------------------------------- 曲名

    def _rename_sel(self):
        sel = self._sel()
        if len(sel) != 1:
            messagebox.showinfo(APP_TITLE, "请选择一首曲目。")
            return
        self._edit_cell(sel[0], "#2")

    def _export_names(self):
        path = filedialog.asksaveasfilename(defaultextension=".txt",
                                            initialfile="曲名表.txt",
                                            filetypes=[("文本", "*.txt")])
        if not path:
            return
        with open(path, "w", encoding="utf-8-sig") as f:
            for t in self.tool.tracks:
                f.write("%03d\t%s\n" % (t.index, t.name))
        self.log("曲名表已导出：%s" % path)

    def _on_double(self, event):
        if self.tree.identify("region", event.x, event.y) != "cell":
            return
        col = self.tree.identify_column(event.x)
        iid = self.tree.focus()
        idx = int(self.tree.item(iid, "values")[0])
        if col == "#2":                    # 曲名
            self._edit_cell(idx, col)
        elif col == "#7":                  # 音质（采样率）
            self._edit_rate(idx)
        elif col == "#9":                  # 音量
            self._edit_vol(idx)

    def _edit_cell(self, idx, col):
        iid = str(idx)
        x, y, w, h = self.tree.bbox(iid, col)
        var = tk.StringVar(value=self.tree.item(iid, "values")[int(col[1:]) - 1])
        ent = ttk.Entry(self.tree, textvariable=var)
        ent.place(x=x, y=y, width=w, height=h)
        ent.focus_set()

        def commit(_e=None):
            val = var.get().strip()
            if col == "#2" and val:
                self.tool.tracks[idx].name = val
            ent.destroy()
            self._refresh()
            self._save_project()
        ent.bind("<Return>", commit)
        ent.bind("<FocusOut>", commit)

    def _edit_rate(self, idx):
        if idx not in self.specs:
            messagebox.showinfo(APP_TITLE, "请先导入音频再单独设置音质。")
            return
        sp = self.specs[idx]
        val = tk.StringVar(value=str(sp.rate))
        dlg = tk.Toplevel(self)
        dlg.title("音质 - 槽%02d" % (idx + 1))
        dlg.grab_set()
        frm = ttk.Frame(dlg, padding=10)
        frm.pack()
        ttk.Label(frm, text="目标采样率（%d-%d）："
                  % (strm.MIN_RATE, strm.MAX_RATE)).pack()
        ttk.Combobox(frm, textvariable=val, values=list(STREAM_RATES),
                     width=10).pack(pady=4)
        ttk.Label(frm, foreground="#666",
                  text="实际值会为对齐块边界微调（首选 ±%d%%）\n"
                       "循环区时长误差 <%.1f%%，前奏音高不变"
                       % (strm.MAX_RATE_DEV * 100, strm.MAX_PITCH_ERR * 100)).pack()

        def ok():
            v = val.get().strip()
            dlg.destroy()
            try:
                rate = int(float(v))
            except ValueError:
                rate = strm.DEFAULT_RATE
            rate = max(strm.MIN_RATE, min(strm.MAX_RATE, rate))
            kw = dict(rate=rate, gain_db=sp.gain_db, normalize=sp.normalize,
                      eq=sp.eq, loop_from=sp.loop_from, loop_end=sp.loop_end,
                      fade_out=sp.fade_out)

            def work():
                new = strm.analyze(strm.StreamSpec(idx, sp.source, **kw))
                self.specs[idx] = new
                self.q.put(("log", "槽%02d → 流式 %.0fHz %d块=%.1f秒 循环起点%.2f秒"
                            % (idx + 1, new.hw_rate, new.total,
                               new.total * strml.CHUNK_SAMPLES / new.hw_rate,
                               new.split_sec)))
            self._bg(work, lambda: (self._refresh(), self._save_project()))
        ttk.Button(frm, text="确定", command=ok).pack(pady=4)

    def _edit_vol(self, idx):
        if idx not in self.specs:
            messagebox.showinfo(APP_TITLE, "请先导入音频再单独设置音量。")
            return
        sp = self.specs[idx]
        dlg = tk.Toplevel(self)
        dlg.title("音量 - 槽%02d" % (idx + 1))
        dlg.grab_set()
        frm = ttk.Frame(dlg, padding=10)
        frm.pack()
        var = tk.DoubleVar(value=sp.gain_db)
        ttk.Label(frm, text="音量 dB：").pack(side="left")
        ttk.Spinbox(frm, from_=-24, to=24, increment=0.5, textvariable=var,
                    width=6).pack(side="left", padx=4)

        def ok():
            sp.gain_db = float(var.get())
            dlg.destroy()
            self._refresh()
            self._save_project()
        ttk.Button(frm, text="确定", command=ok).pack(side="left", padx=6)


def main():
    app = App()
    mainloop = getattr(app, "mainloop")
    mainloop()


if __name__ == "__main__":
    main()
