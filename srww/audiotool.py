# -*- coding: utf-8 -*-
"""外部音频（MP3 等）加载与处理：重采样、音量、淡出、循环点。

2026-10-28 升级（与 K/L 一致）：
- load_audio 三级回退链 soundfile(libsndfile) → miniaudio(dr_mp3) → PyAV：
  libsndfile 1.2.x 对个别 MP3 会报 "Unspecified internal error"，三个解码器
  实现完全独立，任一成功即可；PyAV 逐包解码并跳过坏包（与 ffmpeg 容错一致）。
- 新增第二版响度函数：loudness_normalize / leveler / limiter（sustain 管线用）。
"""
import numpy as np
import soundfile as sf


def load_audio(path):
    """加载音频为 float32 立体声 (N,2) 与采样率。单声道自动复制为双声道。

    依次尝试 soundfile / miniaudio / PyAV，全部失败时抛出带各自错误的
    ValueError（GUI 会完整显示）。
    """
    errs = []
    for name, fn in (("libsndfile", _load_soundfile),
                     ("miniaudio", _load_miniaudio),
                     ("PyAV", _load_av)):
        try:
            return fn(path)
        except Exception as e:
            errs.append("%s: %s" % (name, str(e).strip() or type(e).__name__))
    raise ValueError("无法解码音频文件：%s\n（已尝试三级解码器）\n%s"
                     % (path, "\n".join(errs)))


def _to_stereo_float(pcm_i16, sr):
    """int16 (N,ch) → float32 (N,2)。单声道复制，>2 声道取前两路。"""
    pcm = pcm_i16.astype(np.float32) / 32768.0
    if pcm.shape[1] == 1:
        pcm = np.repeat(pcm, 2, axis=1)
    elif pcm.shape[1] > 2:
        pcm = pcm[:, :2]
    return pcm, int(sr)


def _load_soundfile(path):
    pcm, sr = sf.read(path, dtype="float32", always_2d=True)
    if pcm.shape[1] == 1:
        pcm = np.repeat(pcm, 2, axis=1)
    elif pcm.shape[1] > 2:
        pcm = pcm[:, :2]
    return pcm, sr


def _load_miniaudio(path):
    import miniaudio
    d = miniaudio.decode_file(path)   # S16 立体声（默认重采样到 44100）
    pcm = np.asarray(d.samples, dtype=np.int16).reshape(-1, d.nchannels)
    return _to_stereo_float(pcm, d.sample_rate)


def _load_av(path):
    import av
    with av.open(path) as c:
        stream = c.streams.audio[0]
        rate = int(stream.rate)
        rs = av.AudioResampler(format="s16", layout="stereo", rate=rate)
        chunks = []
        # 逐包解码并跳过坏包（与 ffmpeg 命令行的容错策略一致）：
        # 损伤 MP3 往往只有个别坏帧，整段放弃会救不回来（实测 13142 包仅 1 包坏）
        for packet in c.demux(stream):
            try:
                frames = packet.decode()
            except (av.error.InvalidDataError, EOFError):
                continue
            for frame in frames:
                for out in rs.resample(frame):
                    chunks.append(out.to_ndarray().reshape(-1, 2))
    if not chunks:
        raise ValueError("无音频数据")
    return _to_stereo_float(np.concatenate(chunks), rate)


def resample_n(x, n_out):
    """线性插值重采样到指定样本数（流式块对齐用：块长固定 65536 样本）。"""
    n_out = int(n_out)
    if n_out < 1:
        return x[:1]
    if n_out == len(x):
        return x
    pos = np.linspace(0, len(x) - 1, n_out)
    i0 = np.floor(pos).astype(np.int64)
    i1 = np.minimum(i0 + 1, len(x) - 1)
    frac = (pos - i0).astype(np.float32)
    if x.ndim > 1:
        frac = frac[:, None]
    return x[i0] * (1 - frac) + x[i1] * frac


def resample(x, sr_in, sr_out):
    """线性插值重采样（对 BGM 足够，且无外部依赖）。"""
    if sr_in == sr_out:
        return x
    return resample_n(x, int(round(len(x) * sr_out / sr_in)))


def apply_gain(x, gain_db):
    if gain_db == 0:
        return x
    return x * (10.0 ** (gain_db / 20.0))


def normalize(x, target=0.891):
    peak = float(np.max(np.abs(x))) if len(x) else 0.0
    if peak > 1e-9:
        x = x * (target / peak)
    return x


def fade_out(x, sr, seconds):
    if seconds <= 0:
        return x
    n = min(len(x), int(seconds * sr))
    if n <= 0:
        return x
    g = np.linspace(1.0, 0.0, n, dtype=np.float32)[:, None]
    x = x.copy()
    x[-n:] *= g
    return x


class ProcessedTrack:
    """处理完毕、可写入游戏的音轨数据。"""

    def __init__(self):
        self.rate = 22050
        self.stereo = False
        self.left = None    # int16 np
        self.right = None   # int16 np or None
        self.loop_start = 0  # 采样点
        self.loop_end = -1   # -1 = 数据末尾
        self.source = ""
        self.duration = 0.0

    def est_bytes(self, use_adpcm=True):
        # 当前版本实际写入单声道（L+R 混合）
        return len(self.left) // (2 if use_adpcm else 1)


def process_audio(path, *, rate=22050, stereo=False, gain_db=0.0, normalize_on=False,
                  fade_out_sec=0.0, loop_start_sec=0.0, loop_end_sec=-1.0,
                  progress=None):
    """加载并处理外部音频，返回 ProcessedTrack。"""
    pcm, sr = load_audio(path)
    if progress:
        progress(10)
    pcm = resample(pcm, sr, rate)
    if progress:
        progress(40)
    if not stereo:
        pcm = pcm.mean(axis=1, dtype=np.float32)[:, None]
    if normalize_on:
        pcm = normalize(pcm)
    pcm = apply_gain(pcm, gain_db)
    pcm = fade_out(pcm, rate, fade_out_sec)
    if progress:
        progress(60)
    pcm = np.clip(pcm, -1.0, 1.0)
    t = ProcessedTrack()
    t.rate = rate
    t.stereo = stereo
    t.left = np.asarray(pcm[:, 0] * 32767.0, dtype=np.int16)
    t.right = np.asarray(pcm[:, 1] * 32767.0, dtype=np.int16) if stereo else None
    total = len(t.left)
    ls = int(loop_start_sec * rate) if loop_start_sec and loop_start_sec > 0 else 0
    le = int(loop_end_sec * rate) if loop_end_sec and loop_end_sec > 0 else -1
    t.loop_start = max(0, min(ls, total - 1))
    t.loop_end = -1 if le < 0 else max(t.loop_start + 1, min(le, total))
    t.source = path
    t.duration = total / float(rate)
    if progress:
        progress(100)
    return t


# ============ 响度处理（2026-10-28 第二版音频管线，与 K/L 一致） ============

def block_rms(x, sr, block_ms=250):
    """按块计算单声道 RMS。x: (N,) float32。返回 (rms 数组, 块长)。"""
    bs = max(1, int(sr * block_ms / 1000))
    m = len(x) // bs
    if m == 0:
        r = float(np.sqrt(np.mean(x.astype(np.float64) ** 2) + 1e-12))
        return np.array([max(r, 1e-9)], dtype=np.float64), bs
    xb = x[:m * bs].reshape(m, bs).astype(np.float64)
    return np.sqrt((xb ** 2).mean(axis=1) + 1e-12), bs


def _smooth_log_curve(g, cps, tau_s, zero_phase=True):
    """对块速率的增益序列做对数域单极子平滑（时间常数 tau_s 秒）。

    zero_phase=True 时前向+反向各一遍（零相位：无滞后、转折处不过冲）。
    """
    if len(g) < 2:
        return g.astype(np.float64).copy()
    a = 1.0 - np.exp(-1.0 / max(1e-6, tau_s * cps))
    lg = np.log(np.maximum(g, 1e-6))

    def onepole(x):
        out = np.empty_like(x)
        out[0] = x[0]
        for i in range(1, len(x)):
            out[i] = out[i - 1] + (x[i] - out[i - 1]) * a
        return out

    out = onepole(lg)
    if zero_phase:
        out = onepole(out[::-1])[::-1]
    return np.exp(out)


def _curve_to_samples(g, bs, n):
    """块中心线性插值展开到逐样本。"""
    centers = (np.arange(len(g)) + 0.5) * bs
    return np.interp(np.arange(n), centers, g).astype(np.float32)


def leveler(x, sr, target_rms=None, lo=0.25, hi=4.0, tau_s=0.8, block_ms=250):
    """响度均衡器：把长时响度连续拉向 target（None=各块中位数）。

    增益曲线以 tau_s 秒时间常数平滑（对数域），无段间跳变；增益限幅 ±12dB。
    x: (N,) 单声道 float32。
    """
    rms, bs = block_rms(x, sr, block_ms)
    if target_rms is None:
        target_rms = float(np.median(rms))
    g = np.clip(target_rms / np.maximum(rms, 1e-9), lo, hi)
    g = _smooth_log_curve(g, sr / bs, tau_s)
    return x * _curve_to_samples(g, bs, len(x))


def limiter(x, sr, ceiling=0.97, block_ms=2.0, rel_ms=120.0):
    """峰值限幅器：2ms 块峰值包络 + 前瞻 + 120ms 释放平滑。

    响度推高时削去瞬时峰而不产生硬削波失真。x: (N,) 单声道 float32。
    """
    x = np.asarray(x, dtype=np.float32)
    bs = max(8, int(sr * block_ms / 1000))
    m = len(x) // bs
    if m < 2:
        return np.clip(x, -ceiling, ceiling)
    pk = np.abs(x[:m * bs].reshape(m, bs)).max(axis=1)
    g = np.minimum(1.0, ceiling / np.maximum(pk, 1e-9))
    # 前瞻：增益取相邻块最小（提前压 2ms）
    g = np.minimum(np.minimum(g, np.concatenate([g[1:], g[-1:]])),
                   np.concatenate([g[:1], g[:-1]]))
    # 释放平滑：回升走 120ms 单极子
    a = 1.0 - np.exp(-bs / (sr * rel_ms / 1000.0))
    out = g.copy()
    for i in range(1, m):
        if out[i] > out[i - 1]:
            out[i] = out[i - 1] + (out[i] - out[i - 1]) * a
    y = x * _curve_to_samples(out, bs, len(x))
    np.clip(y, -ceiling, ceiling, out=y)
    return y


def loudness_normalize(x, sr, target_rms=0.20, lo=0.25, hi=4.0):
    """整轨响度归一：单一增益把全曲 RMS 拉向 target（不逐块调，无抽吸）。"""
    rms = float(np.sqrt(np.mean(x.astype(np.float64) ** 2) + 1e-12))
    g = float(np.clip(target_rms / max(rms, 1e-9), lo, hi))
    return x * np.float32(g)


# ============ 段间响度一致性（2026-11-09 修复"一大一小"） ============

def _db(v):
    return 10.0 ** (v / 20.0)


def _active_median(rms):
    """忽略近静音块的中位数——静音尾不该把目标电平拽下去。"""
    ref = float(np.max(rms)) if len(rms) else 0.0
    act = rms[rms > max(ref * 0.02, 1e-5)]
    return float(np.median(act)) if len(act) else max(ref, 1e-9)


def _gain_curve(x, sr, target, lo_db, hi_db, tau_s, block_ms):
    """由逐块 RMS 算出平滑增益曲线；近静音块不抬（避免把底噪放大成嘶声）。"""
    rms, bs = block_rms(x, sr, block_ms)
    g = np.clip(target / np.maximum(rms, 1e-9), _db(lo_db), _db(hi_db))
    g[rms < max(target * 1e-3, _db(-70.0))] = 1.0
    g = _smooth_log_curve(g, sr / bs, tau_s)
    return _curve_to_samples(g, bs, len(x))


def trim_silence(x, sr, rel_db=45.0, abs_db=70.0, block_ms=50, keep_ms=60):
    """剪掉首尾的数字静音，返回 (音频, 头部秒数, 尾部秒数)。

    只剪到"活跃中位数 - rel_db"或绝对 -abs_db 以下，弱奏前奏保留交给均衡器抬。
    不剪的话 MP3 编码静音会白占一个 3.75 秒段，还会被均衡器放大成嘶声。
    """
    mono = x.mean(axis=1, dtype=np.float32) if x.ndim > 1 else x
    bs = max(1, int(sr * block_ms / 1000))
    n = len(mono) // bs
    if n < 4:
        return x, 0.0, 0.0
    xb = mono[:n * bs].reshape(n, bs).astype(np.float64)
    rms = np.sqrt((xb ** 2).mean(axis=1) + 1e-12)
    thr = max(_active_median(rms) * _db(-rel_db), _db(-abs_db))
    idx = np.flatnonzero(rms > thr)
    if not len(idx):
        return x, 0.0, 0.0
    keep = int(sr * keep_ms / 1000)
    a = max(0, int(idx[0]) * bs - keep)
    b = min(len(x), (int(idx[-1]) + 1) * bs + keep)
    return x[a:b], a / float(sr), (len(x) - b) / float(sr)


def loudness_chain(x, sr, *, normalize=True, eq=True, gain_db=0.0,
                   target_rms=0.20, passes=6, block_ms=250, tau_s=0.8):
    """把整轨做成"限幅之后仍然逐段等响"，供链式引擎切段。

    旧管线 leveler -> gain -> limiter 有两处漏响度：
      1. leveler 上限 +12dB 抬不动弱奏前奏（实测某曲首段仍低 10dB）；
      2. 限幅器按波峰因数压减，密集段压得少、稀疏段压得多，把刚均衡好的
         电平又打散 1.4~3.3dB。
    这里把限幅器放进反馈环：每次限幅后重量实际 RMS 再平滑补正，收敛到同一响度。
    增益全程在对数域零相位平滑，段边界没有跳变。
    """
    x = np.asarray(x, dtype=np.float32)
    if normalize:
        x = loudness_normalize(x, sr, target_rms, lo=_db(-24.0), hi=_db(24.0))
    if not eq:
        return limiter(apply_gain(x, gain_db), sr)
    target = _active_median(block_rms(x, sr, block_ms)[0])
    x = x * _gain_curve(x, sr, target, -24.0, 30.0, tau_s, block_ms)
    x = apply_gain(x, gain_db)
    for _ in range(max(1, passes)):
        x = limiter(x, sr)
        rms, _bs = block_rms(x, sr, block_ms)
        x = x * _gain_curve(x, sr, _active_median(rms), -9.0, 9.0, tau_s, block_ms)
    return limiter(x, sr)


