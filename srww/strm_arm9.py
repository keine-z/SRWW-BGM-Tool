# -*- coding: utf-8 -*-
"""ARM9 侧 STRM 钩子：播放/停止/每帧 refill（ARMv5TE 汇编）。

三个单指令补丁点，全部只把一条 bl 改指向 blob 里的桩，桩内先链式调用原
函数再补自己的逻辑，游戏原有行为一条不改：

  HOOK_PLAY  0x02013168  bl 0x0200F280  -> a9_play   （构建期补丁）
  HOOK_STOP  0x0201318C  bl 0x0200F2E8  -> a9_stop   （a9_play 运行时武装）
  HOOK_FRAME 0x020033C8  bl 0x02003314  -> a9_frame  （a9_play 运行时武装）

只有 HOOK_PLAY 在构建期写入：blob 自举即在主 RAM，但 ARM9 在游戏自身的
MPU/cache 维护之前还不能执行它。FRAME 每帧取指、STOP 在标题曲前的声音初始化
就触发，都早于那个时刻 -> 构建期补丁会黑屏。PLAY 触发得晚，故由它首次运行时
把 FRAME/STOP 两条 BL 现场写回（字来自 builder 填的武装表）并 invalidate I-cache。

音量策略：builder 给每首流式曲装一个「静音 SSEQ」，原播放路径照常跑完，
SDK 播放器槽位正常初始化并运行，游戏的淡入淡出/停止/音量全部原样生效。
BGM 槽 0 在 0x020B7540，+4 是 12bit 定点音量，淡变路径 0x0200F648 直接写
它；每帧钩子把 [0x020B7544]>>12 写进 C_VOL 并 flush（电平式，不发命令），
ARM7 播放中每次轮询直接镜像 C_VOL。音量绝不写 C_CMD，否则同帧的淡变会覆盖
尚未被 ARM7 取走的 START，导致切歌后永久无声。

cache 一致性：
- ARM9 有 D-cache，ARM7 没有。写完音频缓冲和 CMD 必须 DC_FlushRange +
  DC_DrainWriteBuffer，ARM7 才看得到。
- 读 STATUS 前必须 DC_InvalidateRange；ARM9 从不写 STATUS，该 line 永远
  不脏，invalidate 不会丢数据。
- CMD 分三条独占 line，C_SEQ 放最后一条，DC_FlushRange 升序 clean 保证
  ARM7 见到新序号时载荷已经落地。
- blob 由 bootrom 在 arm9 入口前搬好，入口 0x02000A8C/A90 无条件整体
  invalidate I-cache 与 D-cache，所以代码/状态/曲目表首次读就是新的，
  不需要额外的一次性初始化钩子。

工具链坑：keystone 0.9.2 在字面池之后会把「bl 绝对地址」的位移算错（实测
池后第一条偏 +0x10，越往后偏得越多；.set 绑定符号同样错）。所以调用游戏
函数一律走 callx 伪指令 -> ldr r12,=addr / mov lr,pc / bx r12，目标地址来自
字面池，由 verify() 逐个核对。内部 bl 标签不受影响。
"""
import re

from . import strm_layout as L
from . import strm_asm

# callx {ADDR} -> pool-loaded indirect call (see module docstring)
_CALLX = re.compile(r"^([ \t]*)callx[ \t]+\{(\w+)\}[ \t]*$", re.M)

_SRC = """
@ ==== per-frame hook ====
@ The original runs first: it advances the game's BGM fade, and we mirror
@ the volume it produces. HOOK_FRAME has exactly one back edge
@ (0x020034BC b 0x020033C8) so this fires once per frame.
a9_frame:
    push    {{r4-r8, lr}}
    callx   {A9_FRAME_ORIG}
    ldr     r4, ={A9_STATE}
    ldr     r5, ={CMD_BASE}
    ldr     r6, ={STATUS_BASE}
    bl      a9_stream_tick
    pop     {{r4-r8, pc}}
.ltorg

@ ==== BGM play hook ====
@ r0 = song id. The original still loads the silent SSEQ and initialises
@ the SDK player slot, so every game-side volume/fade/stop path survives.
@ Also arms the frame + stop hooks here, once: the blob is RAM-resident from
@ boot but ARM9 cannot execute it until the game's own MPU/cache maintenance,
@ which has run by the time BGM plays. HOOK_FRAME and HOOK_STOP stay stock
@ until then (both fire early enough to hang a build-time patch). The two BL
@ words come from the builder-filled arming table, not compile-time constants.
a9_play:
    push    {{r4-r8, lr}}
    mov     r7, r0
    ldr     r4, ={A9_STATE}
    ldr     r0, [r4, #{A9_ARMED}]
    cmp     r0, #0
    bne     play_armed
    mov     r0, #1
    str     r0, [r4, #{A9_ARMED}]
    ldr     r0, ={HOOK_FRAME}
    ldr     r1, [r4, #{A9_ARM_FRAME}]
    str     r1, [r0]
    ldr     r0, ={HOOK_STOP}
    ldr     r1, [r4, #{A9_ARM_STOP}]
    str     r1, [r0]
    ldr     r0, ={HOOK_FRAME}
    mov     r1, #4
    callx   {DC_FLUSH}
    ldr     r0, ={HOOK_STOP}
    mov     r1, #4
    callx   {DC_FLUSH}
    callx   {DC_DRAIN}
    mcr     p15, 0, r0, c7, c5, 0
play_armed:
    mov     r0, r7
    callx   {A9_PLAY_ORIG}
    ldr     r4, ={A9_STATE}
    ldr     r5, ={CMD_BASE}
    ldr     r6, ={STATUS_BASE}
    @ the original stores the id at BGM_PLAYER_TABLE+0 only on success;
    @ an early return (sound disabled) leaves the old value, so skip.
    ldr     r0, ={BGM_PLAYER_TABLE}
    ldr     r0, [r0]
    cmp     r0, r7
    bne     play_done
    str     r7, [r4, #{A9_SONG}]
    str     r7, [r5, #{C_SONG}]
    mov     r0, r7
    bl      a9_song_lookup
    mov     r8, r0
    cmp     r8, #0
    beq     play_notstream
    @ New song is streamed: go straight to START. ARM7 strm_start self-halts
    @ the old stream and re-locks without ever unlocking channel 13, so the
    @ driver allocator cannot grab it in a STOP->START gap (the prefill
    @ cartridge read would otherwise sit between the two commands).
    mov     r0, r8
    bl      a9_start_stream
    b       play_done
play_notstream:
    @ New song is not streamed: stop and unlock the old stream.
    bl      a9_stop_stream
play_done:
    pop     {{r4-r8, pc}}
.ltorg

@ ==== BGM stop hook ====
a9_stop:
    push    {{r4-r8, lr}}
    mov     r7, r0
    ldr     r4, ={A9_STATE}
    ldr     r5, ={CMD_BASE}
    ldr     r6, ={STATUS_BASE}
    bl      a9_stop_stream
    mov     r0, r7
    callx   {A9_STOP_ORIG}
    pop     {{r4-r8, pc}}
.ltorg

@ ==== song table lookup ====
@ r0 = song id -> r0 = entry pointer, or 0 when the song is not streamed.
@ Leaf: touches only r0-r2, so the caller's r4-r8 stay live.
a9_song_lookup:
    cmp     r0, #{SONGTAB_COUNT}
    bhs     sl_fail
    ldr     r1, ={SONGTAB}
    add     r1, r1, r0, lsl #4
    ldr     r2, [r1, #{E_FILEID}]
    cmp     r2, #0
    beq     sl_fail
    mov     r0, r1
    bx      lr
sl_fail:
    mov     r0, #0
    bx      lr
.ltorg

@ ==== is the SDK cart manager busy? ====
@ -> r0 = 1 when a cartridge operation is in flight, 0 when it is safe to do a
@ blocking SDAT read. The game's own big loads (maps, the attract demo) hold the
@ SDK ROM lock across frames; a blocking SDAT_READ started then queues behind
@ that job and the FS completion wait (IRQs masked) can never be satisfied, so
@ the whole ARM9 idles forever. Leaf: touches r0-r3 only, keeps r4-r8 live.
a9_cart_busy:
    ldr     r0, ={CART_MGR}
    ldr     r1, [r0, #{CART_MGR_OWNER_OFF}]
    ldr     r2, ={CART_MGR_FREE}
    cmp     r1, r2
    bne     cb_busy
    ldr     r1, [r0, #{CART_MGR_LOCK_OFF}]
    cmp     r1, #0
    bne     cb_busy
    ldr     r1, [r0, #{CART_MGR_BUSY_OFF}]
    tst     r1, #{CART_BUSY_BIT}
    bne     cb_busy
    @ shared SDAT file context / device must be completely idle too
    ldr     r0, ={SDAT_FS_PTR}
    ldr     r0, [r0]
    cmp     r0, #0
    beq     cb_free
    ldr     r1, [r0, #{SDAT_FS_CTX_OFF}]
    tst     r1, #{FS_CTX_BUSY_MASK}
    bne     cb_busy
    ldr     r1, [r0, #{SDAT_FS_DEV_OFF}]
    cmp     r1, #0
    beq     cb_free
    ldr     r2, [r1, #{FS_DEV_FLAGS_OFF}]
    tst     r2, #{FS_DEV_BUSY_MASK}
    bne     cb_busy
    ldr     r2, [r1, #{FS_DEV_QUEUE_OFF}]
    cmp     r2, #0
    bne     cb_busy
cb_free:
    mov     r0, #0
    bx      lr
cb_busy:
    mov     r0, #1
    bx      lr
.ltorg

@ ==== start a stream ====
@ r0 = song table entry pointer
a9_start_stream:
    push    {{r4-r8, lr}}
    mov     r7, r0
    @ Never prefill while the cartridge is owned by the game: defer the start
    @ and let the frame hook retry once the SDK cart lock is free again.
    bl      a9_cart_busy
    cmp     r0, #0
    beq     ss_go
    mov     r0, #1
    str     r0, [r4, #{A9_PENDING}]
    b       ss_done
ss_go:
    mov     r0, #0
    str     r0, [r4, #{A9_PENDING}]
    ldr     r0, [r7, #{E_FILEID}]
    str     r0, [r4, #{A9_FILEID}]
    str     r0, [r5, #{C_FILEID}]
    ldr     r0, [r7, #{E_DATAOFF}]
    str     r0, [r4, #{A9_STREAMOFF}]
    ldrh    r0, [r7, #{E_TOTAL}]
    str     r0, [r4, #{A9_TOTAL}]
    str     r0, [r5, #{C_TOTAL}]
    ldrh    r0, [r7, #{E_LOOP}]
    str     r0, [r4, #{A9_LOOPCHUNK}]
    ldr     r1, ={SONG_NO_LOOP}
    cmp     r0, r1
    mvneq   r0, #0
    str     r0, [r5, #{C_LOOP}]
    ldrh    r0, [r7, #{E_DIVISOR}]
    str     r0, [r4, #{A9_DIVISOR}]
    str     r0, [r5, #{C_RATEDIV}]
    lsl     r0, r0, #{TICKS_PER_CHUNK_SHIFT}
    str     r0, [r5, #{C_TPC}]
    ldrh    r0, [r7, #{E_VOL}]
    str     r0, [r5, #{C_VOL}]
    str     r0, [r4, #{A9_LASTVOL}]
    mov     r0, #{PAN_CENTER}
    str     r0, [r5, #{C_PAN}]
    mov     r0, #0
    str     r0, [r4, #{A9_NEXTFILL}]
    str     r0, [r4, #{A9_FILLA}]
    str     r0, [r4, #{A9_FILLB}]
    str     r0, [r5, #{C_FILLA}]
    str     r0, [r5, #{C_FILLB}]
    str     r0, [r5, #{C_FLAGS}]
    @ prefill chunk 0 so ARM7 has something to play the moment it starts
    mov     r0, #0
    bl      a9_fill_chunk
    cmp     r0, #0
    beq     ss_fail
    mov     r0, #1
    str     r0, [r4, #{A9_NEXTFILL}]
    mov     r0, #{CMD_START}
    bl      a9_send_cmd
    mov     r0, #1
    str     r0, [r4, #{A9_ACTIVE}]
    b       ss_done
ss_fail:
    mov     r0, #0
    str     r0, [r4, #{A9_ACTIVE}]
    @ prefill failed and START was never published: ARM7 may still be playing
    @ the old stream with channel 13 locked, so issue STOP to halt and unlock.
    mov     r0, #{CMD_STOP}
    bl      a9_send_cmd
ss_done:
    pop     {{r4-r8, pc}}
.ltorg

@ ==== stop the stream ====
a9_stop_stream:
    push    {{r4-r8, lr}}
    mov     r0, #0
    str     r0, [r4, #{A9_PENDING}]
    ldr     r0, [r4, #{A9_ACTIVE}]
    cmp     r0, #0
    beq     st_done
    mov     r0, #{CMD_STOP}
    bl      a9_send_cmd
    mov     r0, #0
    str     r0, [r4, #{A9_ACTIVE}]
st_done:
    pop     {{r4-r8, pc}}
.ltorg

@ ==== publish a command ====
@ r0 = CMD_*. Payload first, sequence number last, then one ascending
@ clean of all three lines: ARM7 can never see a new seq with a stale cmd.
a9_send_cmd:
    push    {{r4-r8, lr}}
    str     r0, [r5, #{C_CMD}]
    ldr     r0, [r4, #{A9_SEQ}]
    add     r0, r0, #1
    str     r0, [r4, #{A9_SEQ}]
    str     r0, [r5, #{C_SEQ}]
    bl      a9_flush_cmd
    pop     {{r4-r8, pc}}
.ltorg

a9_flush_cmd:
    push    {{r4-r8, lr}}
    ldr     r0, ={CMD_BASE}
    ldr     r1, ={CMD_SIZE}
    callx   {DC_FLUSH}
    callx   {DC_DRAIN}
    pop     {{r4-r8, pc}}
.ltorg

@ ==== read one chunk into its ping-pong buffer ====
@ r0 = chunk index -> r0 = 1 on success, 0 on cartridge read failure.
@ Even chunk -> BUF_A, odd -> BUF_B. Does not touch CMD; the caller
@ publishes the fill counter once it is safe to do so.
a9_fill_chunk:
    push    {{r4-r8, lr}}
    mov     r8, r0
    and     r0, r0, #1
    ldr     r1, ={BUF_A}
    ldr     r2, ={BUF_B}
    cmp     r0, #0
    movne   r1, r2
    mov     r7, r1
    ldr     r2, ={CHUNK_BYTES}
    mul     r3, r8, r2
    ldr     r0, [r4, #{A9_STREAMOFF}]
    add     r3, r0, r3
    ldr     r0, [r4, #{A9_FILEID}]
    mov     r1, r7
    callx   {SDAT_READ}
    cmp     r0, #0
    ble     fc_fail
    @ the SPU DMAs straight out of RAM, so the clean must complete first
    mov     r0, r7
    ldr     r1, ={CHUNK_BYTES}
    callx   {DC_FLUSH}
    callx   {DC_DRAIN}
    and     r0, r8, #1
    ldr     r1, [r4, #{A9_FILLA}]
    ldr     r2, [r4, #{A9_FILLB}]
    cmp     r0, #0
    movne   r1, r2
    add     r1, r1, #1
    cmp     r0, #0
    streq   r1, [r4, #{A9_FILLA}]
    strne   r1, [r4, #{A9_FILLB}]
    streq   r1, [r5, #{C_FILLA}]
    strne   r1, [r5, #{C_FILLB}]
    mov     r0, #1
    b       fc_done
fc_fail:
    mov     r0, #0
fc_done:
    pop     {{r4-r8, pc}}
.ltorg

@ ==== per-frame body ====
a9_stream_tick:
    push    {{r4-r8, lr}}
    @ A start that was deferred because the cartridge was owned by the game is
    @ retried here, once the SDK cart lock is free again.
    ldr     r0, [r4, #{A9_PENDING}]
    cmp     r0, #0
    beq     tk_active
    bl      a9_cart_busy
    cmp     r0, #0
    bne     tk_done
    ldr     r0, [r4, #{A9_SONG}]
    bl      a9_song_lookup
    cmp     r0, #0
    beq     tk_drop
    bl      a9_start_stream
    b       tk_done
tk_drop:
    mov     r0, #0
    str     r0, [r4, #{A9_PENDING}]
    b       tk_done
tk_active:
    ldr     r0, [r4, #{A9_ACTIVE}]
    cmp     r0, #0
    beq     tk_done
    @ ARM7 owns STATUS; ARM9 never writes it, so the line is never dirty
    ldr     r0, ={STATUS_BASE}
    mov     r1, #{STATUS_SIZE}
    callx   {DC_INVALIDATE}
    @ mirror the game's 12bit fixed point BGM volume, fades included
    ldr     r0, ={BGM_VOL_ADDR}
    ldr     r0, [r0]
    asr     r0, r0, #{VOL_SHIFT}
    cmp     r0, #0
    movlt   r0, #0
    cmp     r0, #{VOL_MAX}
    movgt   r0, #{VOL_MAX}
    ldr     r1, [r4, #{A9_LASTVOL}]
    cmp     r0, r1
    beq     tk_refill
    str     r0, [r4, #{A9_LASTVOL}]
    str     r0, [r5, #{C_VOL}]
    @ publish the volume as a level, NOT a command: ARM7 mirrors C_VOL every
    @ poll. Bumping C_CMD here could overwrite a START issued this same frame
    @ before ARM7 polls it, dropping the START -> silent switch.
    bl      a9_flush_cmd
tk_refill:
    bl      a9_refill
tk_done:
    pop     {{r4-r8, pc}}
.ltorg

@ ==== keep both buffers fed ====
@ A buffer may be overwritten only when ARM7 has consumed everything we
@ filled into it (fillSeq == consumeSeq). At most two fills per frame:
@ after the second, the next target is the buffer we just filled.
a9_refill:
    push    {{r4-r8, lr}}
rf_loop:
    @ Never start a blocking cartridge read while the SDK cart manager is busy.
    @ The game's map/attract loads hold the ROM lock across frames; a read of
    @ ours queued behind them never completes (the FS wait masks IRQs) and the
    @ whole game idles forever. Skip and retry next frame: the ~3s ping-pong
    @ runway makes a missed frame harmless.
    bl      a9_cart_busy
    cmp     r0, #0
    bne     rf_busy
    mov     r0, #0
    str     r0, [r4, #{A9_GUARD_RUN}]
    ldr     r7, [r4, #{A9_NEXTFILL}]
    ldr     r0, [r4, #{A9_TOTAL}]
    cmp     r7, r0
    blo     rf_have
    ldr     r0, [r4, #{A9_LOOPCHUNK}]
    ldr     r1, ={SONG_NO_LOOP}
    cmp     r0, r1
    beq     rf_done
    mov     r7, r0
    str     r7, [r4, #{A9_NEXTFILL}]
rf_have:
    and     r8, r7, #1
    ldr     r0, ={STATUS_BASE}
    cmp     r8, #0
    ldreq   r1, [r4, #{A9_FILLA}]
    ldrne   r1, [r4, #{A9_FILLB}]
    ldreq   r2, [r0, #{T_CONSA}]
    ldrne   r2, [r0, #{T_CONSB}]
    cmp     r1, r2
    bne     rf_done
    mov     r0, r7
    bl      a9_fill_chunk
    cmp     r0, #0
    beq     rf_done
    ldr     r0, [r4, #{A9_NEXTFILL}]
    add     r0, r0, #1
    str     r0, [r4, #{A9_NEXTFILL}]
    bl      a9_flush_cmd
    b       rf_loop
rf_busy:
    ldr     r0, [r4, #{A9_GUARD_SKIP}]
    add     r0, r0, #1
    str     r0, [r4, #{A9_GUARD_SKIP}]
    ldr     r0, [r4, #{A9_GUARD_RUN}]
    add     r1, r0, #1
    str     r1, [r4, #{A9_GUARD_RUN}]
    ldr     r2, [r4, #{A9_GUARD_MAX}]
    cmp     r1, r2
    strhi   r1, [r4, #{A9_GUARD_MAX}]
    b       rf_done
rf_done:
    pop     {{r4-r8, pc}}
.ltorg

"""

EXTERNAL = (L.A9_FRAME_ORIG, L.A9_PLAY_ORIG, L.A9_STOP_ORIG,
            L.SDAT_READ, L.DC_FLUSH, L.DC_INVALIDATE, L.DC_DRAIN)

ENTRIES = ("a9_frame", "a9_play", "a9_stop")


def source():
    def expand(m):
        pad, name = m.group(1), m.group(2)
        return ("%sldr     r12, ={%s}\n%smov     lr, pc\n%sbx      r12"
                % (pad, name, pad, pad))
    return strm_asm.render(_CALLX.sub(expand, _SRC), L)


def build(base=None):
    return strm_asm.assemble(source(), L.A9_CODE if base is None else base)


def symbols(base=None):
    return strm_asm.symbols(source(), L.A9_CODE if base is None else base)


def hook_words(base=None):
    """The replacement BL words, keyed by patch site address."""
    sym = symbols(base)
    return {L.HOOK_FRAME: L.bl_word(L.HOOK_FRAME, sym["a9_frame"]),
            L.HOOK_PLAY: L.bl_word(L.HOOK_PLAY, sym["a9_play"]),
            L.HOOK_STOP: L.bl_word(L.HOOK_STOP, sym["a9_stop"])}


def verify(blob, base=None, verbose=False):
    base = L.A9_CODE if base is None else base
    expected = {getattr(L, k) for k in dir(L)
                if k.isupper() and isinstance(getattr(L, k), int)}
    # no direct external BL is allowed: keystone mis-encodes those after a
    # literal pool, so every game call must go through the callx idiom
    probs = strm_asm.verify(blob, base, L.A9_CODE_SIZE, external=(),
                            expected=expected, armv4=False, verbose=verbose)
    sym = symbols(base)
    for name in ENTRIES:
        if name not in sym:
            probs.append("missing entry symbol %s" % name)

    rows = strm_asm.walk(blob, base)
    indirect = 0
    for i, (a, mn, ops, is_code) in enumerate(rows):
        if not is_code:
            continue
        w = strm_asm.word_at(blob, base, a)
        if w == 0xE12FFF1C:                         # bx r12
            indirect += 1
            if i == 0 or strm_asm.word_at(blob, base, rows[i - 1][0]) != 0xE1A0E00F:
                probs.append("bx r12 at %08X not preceded by mov lr,pc" % a)
        t = strm_asm.ldrlit(w, a)
        if t is not None and ((w >> 12) & 0xF) == 12:
            val = strm_asm.word_at(blob, base, t)
            if val not in EXTERNAL:
                probs.append("ldr r12 at %08X loads non-external %08X" % (a, val))
    if indirect != 12:
        probs.append("expected 12 indirect game calls, found %d" % indirect)

    if not probs:
        # every entry must start with the 6-register push that keeps the
        # game's r4-r8 and 8-byte stack alignment intact
        for name in ENTRIES:
            w = strm_asm.word_at(blob, base, sym[name])
            if w != 0xE92D41F0:                     # push {r4-r8, lr}
                probs.append("%s at %08X starts with %08X, not push {r4-r8,lr}"
                             % (name, sym[name], w))
        # FRAME_BL_WORD is a compile-time constant targeting A9_CODE, so the
        # frame entry must actually sit there for the runtime arming to work
        if sym["a9_frame"] != L.A9_CODE:
            probs.append("a9_frame at %08X != A9_CODE %08X (FRAME_BL_WORD invalid)"
                         % (sym["a9_frame"], L.A9_CODE))
    return probs


if __name__ == "__main__":
    blob, n = build()
    print("ARM9 hooks: %d instructions, %d bytes (limit %d)"
          % (n, len(blob), L.A9_CODE_SIZE))
    probs = verify(blob, verbose=True)
    print()
    if probs:
        print("VERIFY FAILED:")
        for p in probs:
            print("  -", p)
    else:
        print("VERIFY OK")
        for k, v in sorted(symbols().items()):
            print("  %-16s %08X" % (k, v))
        print("hook words:")
        sym = symbols()
        for site, name in ((L.HOOK_FRAME, "a9_frame"), (L.HOOK_PLAY, "a9_play"),
                           (L.HOOK_STOP, "a9_stop")):
            print("  %08X: %08X -> %s @ %08X (orig %08X)"
                  % (site, hook_words()[site], name, sym[name],
                     L.ORIG_WORDS[site]))