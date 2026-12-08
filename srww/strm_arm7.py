# -*- coding: utf-8 -*-
"""ARM7 侧 STRM 流式播放器（ARMv4T 汇编，keystone 汇编 + capstone 校验）。

挂在 ARM7 主循环那条 BL 上（原目标是叶子 LCG 随机数函数，必须链式保留）。
每次主循环迭代轮询一次：处理 ARM9 命令、按 TM2 推进播放、发布状态。

硬件要点：
- NDS7 SPU 寄存器除 SOUNDxCNT 外全部只写，无法回读播放位置 -> 用 TM2 推算。
- TM2 与 SPU 共用 33513982Hz 晶振，65536 样本恰好 = 128*divisor 个 F/1024 tick，
  整数比较即可精确切块，无需除法，长期零漂移。
- ADPCM 循环时硬件在 loopStart 处快照 index/pcm16 并在每次回绕时恢复，所以
  单个静态缓冲内循环是无损的；但绝不能边播边改写 -> 乒乓双缓冲，每块自带
  4 字节上下文头（STRM/HWAS 的分块模型）。
- 声道预留走驱动自带的 SND_LockChannel：它把 bit 写进 [0x03808BE0]，
  分配器 0x02388154 无条件用该掩码排除候选声道。voice 表槽位保持全零，
  处理循环按 [voice+3] 的 bit3-5 门控，因此不会碰我们的声道。
"""
from . import strm_layout as L

_SRC = """
@ ==== hook stub ====
@ Replaces the main-loop bl to RT_PRNG. That is a leaf LCG with two
@ other callers, so it must still run or the driver RNG stalls.
strm_hook:
    push    {{lr}}
    bl      {RT_PRNG}
    bl      strm_poll
    pop     {{pc}}
.ltorg

@ ==== main poll ====
@ r4=state r5=cmd r6=status; every callee preserves these three.
strm_poll:
    push    {{r4-r11, lr}}
    sub     sp, #4
    ldr     r4, ={A7_STATE}
    ldr     r5, ={CMD_BASE}
    ldr     r6, ={STATUS_BASE}
    ldr     r0, [r4, #{S_POLLS}]
    add     r0, r0, #1
    str     r0, [r4, #{S_POLLS}]
    ldr     r0, [r5, #{C_SEQ}]
    ldr     r1, [r4, #{S_LASTCMD}]
    cmp     r0, r1
    beq     poll_play
    str     r0, [r4, #{S_LASTCMD}]
    str     r0, [r6, #{T_ACK}]
    ldr     r0, [r5, #{C_CMD}]
    cmp     r0, #{CMD_START}
    beq     poll_do_start
    cmp     r0, #{CMD_STOP}
    beq     poll_do_stop
    b       poll_play
poll_do_start:
    bl      strm_start
    b       poll_play
poll_do_stop:
    bl      strm_stop
    b       poll_play
poll_play:
    ldr     r0, [r4, #{S_PLAYING}]
    cmp     r0, #0
    beq     poll_status
    bl      strm_setvol
    bl      strm_advance
poll_status:
    ldr     r0, [r4, #{S_PLAYING}]
    str     r0, [r6, #{T_STATE}]
    ldr     r0, [r4, #{S_CURBUF}]
    str     r0, [r6, #{T_CURBUF}]
    ldr     r0, [r4, #{S_CHUNK}]
    str     r0, [r6, #{T_CHUNK}]
    ldr     r0, [r4, #{S_CONSA}]
    str     r0, [r6, #{T_CONSA}]
    ldr     r0, [r4, #{S_CONSB}]
    str     r0, [r6, #{T_CONSB}]
    ldr     r0, [r4, #{S_UNDERRUN}]
    str     r0, [r6, #{T_UNDERRUN}]
    ldr     r0, [r4, #{S_PLAYED}]
    str     r0, [r6, #{T_PLAYED}]
    add     sp, #4
    pop     {{r4-r11, pc}}
.ltorg

@ ==== start ====
strm_start:
    push    {{r4-r8, lr}}
    ldr     r0, [r4, #{S_PLAYING}]
    cmp     r0, #0
    beq     ss_nohalt
    bl      strm_halt
ss_nohalt:
    ldr     r0, ={LOCK_MASK}
    mov     r1, #0
    ldr     r12, ={RT_LOCKCHANNEL}
    mov     lr, pc
    bx      r12
    mov     r0, #1
    str     r0, [r4, #{S_LOCKED}]
    ldr     r0, [r5, #{C_RATEDIV}]
    str     r0, [r4, #{S_RATEDIV}]
    ldr     r0, [r5, #{C_TPC}]
    str     r0, [r4, #{S_TPC}]
    ldr     r0, [r5, #{C_TOTAL}]
    str     r0, [r4, #{S_TOTAL}]
    ldr     r0, [r5, #{C_LOOP}]
    str     r0, [r4, #{S_LOOP}]
    ldr     r0, [r5, #{C_VOL}]
    str     r0, [r4, #{S_VOL}]
    ldr     r0, [r5, #{C_PAN}]
    str     r0, [r4, #{S_PAN}]
    mov     r0, #0
    str     r0, [r4, #{S_CHUNK}]
    str     r0, [r4, #{S_CURBUF}]
    str     r0, [r4, #{S_TICKS}]
    str     r0, [r4, #{S_CONSA}]
    str     r0, [r4, #{S_CONSB}]
    str     r0, [r4, #{S_UNDERRUN}]
    str     r0, [r4, #{S_PLAYED}]
    str     r0, [r4, #{S_LASTTM}]
    str     r0, [r4, #{S_MAXOVR}]
    str     r0, [r4, #{S_LASTOVR}]
    str     r0, [r4, #{S_SWITCHES}]
    ldr     r1, ={TM2CNT_L}
    strh    r0, [r1]
    ldr     r1, ={TM2CNT_H}
    mov     r0, #{TM2_START}
    strh    r0, [r1]
    mov     r0, #0
    bl      strm_switch
    mov     r0, #1
    str     r0, [r4, #{S_PLAYING}]
    pop     {{r4-r8, pc}}
.ltorg

@ ==== stop / halt ====
strm_stop:
    push    {{r4-r8, lr}}
    bl      strm_halt
    ldr     r0, [r4, #{S_LOCKED}]
    cmp     r0, #0
    beq     sp_done
    ldr     r0, ={LOCK_MASK}
    mov     r1, #0
    ldr     r12, ={RT_UNLOCKCHANNEL}
    mov     lr, pc
    bx      r12
    mov     r0, #0
    str     r0, [r4, #{S_LOCKED}]
sp_done:
    pop     {{r4-r8, pc}}
.ltorg

strm_halt:
    push    {{r4-r8, lr}}
    ldr     r1, ={CH_BASE}
    ldr     r0, [r1]
    bic     r0, r0, #0x80000000
    str     r0, [r1]
    ldr     r1, ={TM2CNT_H}
    mov     r0, #0
    strh    r0, [r1]
    str     r0, [r4, #{S_PLAYING}]
    pop     {{r4-r8, pc}}
.ltorg

@ ==== volume / pan ====
@ Applied as a LEVEL every poll while playing, not as a command. C_CMD is a
@ single slot polled once per pass, so a fade tick must never write it: if
@ SETVOL overwrote a START issued in the same poll window, the START would be
@ dropped and the stream would stay silent. Keeping volume out of C_CMD means
@ only START/STOP ever occupy it, and dropping STOP is benign (START self-halts).
@ Write byte0 (vol) and byte2 (pan) only, never bit31, so no restart.
strm_setvol:
    push    {{r4-r8, lr}}
    ldr     r0, [r5, #{C_VOL}]
    str     r0, [r4, #{S_VOL}]
    ldr     r0, [r5, #{C_PAN}]
    str     r0, [r4, #{S_PAN}]
    ldr     r0, [r4, #{S_PLAYING}]
    cmp     r0, #0
    beq     sv_done
    ldr     r1, ={CH_BASE}
    ldr     r0, [r4, #{S_VOL}]
    strb    r0, [r1]
    ldr     r0, [r4, #{S_PAN}]
    strb    r0, [r1, #2]
sv_done:
    pop     {{r4-r8, pc}}
.ltorg

@ ==== advance from TM2 ====
strm_advance:
    push    {{r4-r8, lr}}
    ldr     r1, ={TM2CNT_L}
    ldrh    r0, [r1]
    ldr     r1, [r4, #{S_LASTTM}]
    str     r0, [r4, #{S_LASTTM}]
    sub     r0, r0, r1
    lsl     r0, r0, #16
    lsr     r0, r0, #16
    ldr     r1, [r4, #{S_TICKS}]
    add     r1, r1, r0
    ldr     r2, [r4, #{S_TPC}]
    cmp     r1, r2
    blo     adv_store
    @ overshoot = ticks already played past the chunk end (hardware wrapped and
    @ is replaying the chunk head for this long). Diagnostic only.
    sub     r3, r1, r2
    str     r3, [r4, #{S_LASTOVR}]
    ldr     r0, [r4, #{S_MAXOVR}]
    cmp     r3, r0
    strhi   r3, [r4, #{S_MAXOVR}]
    mov     r1, #0
    str     r1, [r4, #{S_TICKS}]
    bl      adv_next
    b       adv_done
adv_store:
    str     r1, [r4, #{S_TICKS}]
adv_done:
    pop     {{r4-r8, pc}}
.ltorg

@ ==== chunk advance / buffer switch ====
adv_next:
    push    {{r4-r8, lr}}
    ldr     r7, [r4, #{S_CHUNK}]
    add     r7, r7, #1
    ldr     r0, [r4, #{S_TOTAL}]
    cmp     r7, r0
    blo     an_have
    ldr     r0, [r4, #{S_LOOP}]
    cmn     r0, #1
    beq     an_end
    mov     r7, r0
    b       an_have
an_end:
    bl      strm_stop
    b       an_done
an_have:
    str     r7, [r4, #{S_CHUNK}]
    and     r8, r7, #1
    cmp     r8, #0
    ldreq   r1, [r5, #{C_FILLA}]
    ldreq   r2, [r4, #{S_CONSA}]
    ldrne   r1, [r5, #{C_FILLB}]
    ldrne   r2, [r4, #{S_CONSB}]
    cmp     r1, r2
    bls     an_underrun
    @ release the buffer we are leaving (independent of the target)
    ldr     r0, [r4, #{S_CURBUF}]
    cmp     r0, #0
    ldreq   r1, [r4, #{S_CONSA}]
    ldrne   r1, [r4, #{S_CONSB}]
    add     r1, r1, #1
    cmp     r0, #0
    streq   r1, [r4, #{S_CONSA}]
    strne   r1, [r4, #{S_CONSB}]
    mov     r0, r8
    bl      strm_switch
    ldr     r0, [r4, #{S_SWITCHES}]
    add     r0, r0, #1
    str     r0, [r4, #{S_SWITCHES}]
    ldr     r0, [r4, #{S_PLAYED}]
    add     r0, r0, #1
    str     r0, [r4, #{S_PLAYED}]
    b       an_done
an_underrun:
    ldr     r0, [r4, #{S_UNDERRUN}]
    add     r0, r0, #1
    str     r0, [r4, #{S_UNDERRUN}]
    ldr     r0, [r4, #{S_CHUNK}]
    sub     r0, r0, #1
    str     r0, [r4, #{S_CHUNK}]
    ldr     r0, [r4, #{S_TPC}]
    str     r0, [r4, #{S_TICKS}]
an_done:
    pop     {{r4-r8, pc}}
.ltorg

@ ==== program the SPU and start a chunk ====
@ r0 = target buffer (0=A, 1=B)
strm_switch:
    push    {{r4-r8, lr}}
    mov     r7, r0
    ldr     r1, ={BUF_A}
    ldr     r2, ={BUF_B}
    cmp     r7, #0
    movne   r1, r2
    ldr     r2, ={CH_BASE}
    ldr     r0, [r2]
    bic     r0, r0, #0x80000000
    str     r0, [r2]
    str     r1, [r2, #4]
    ldr     r0, [r4, #{S_RATEDIV}]
    rsb     r0, r0, #0x10000
    strh    r0, [r2, #8]
    ldr     r0, ={CHUNK_PNT}
    strh    r0, [r2, #10]
    ldr     r0, ={CHUNK_WORDS}
    str     r0, [r2, #12]
    ldr     r0, [r4, #{S_VOL}]
    ldr     r3, [r4, #{S_PAN}]
    orr     r0, r0, r3, lsl #16
    ldr     r3, ={CNT_BASE_VAL}
    orr     r0, r0, r3
    str     r0, [r2]
    mov     r0, #{CNT_START_BYTE}
    strb    r0, [r2, #3]
    str     r7, [r4, #{S_CURBUF}]
    pop     {{r4-r8, pc}}
.ltorg
"""


def source():
    from . import strm_asm
    return strm_asm.render(_SRC, L)


def build(base=None):
    """Assemble the ARM7 player. Returns (bytes, instruction count).

    Default base is A7_CODE: the whole blob is scatter-copied from the load
    point to BLOB_BASE at boot, and ARM7 executes the player there, so all
    PC-relative literals/branches resolve for A7_CODE (= BLOB_BASE).
    """
    from . import strm_asm
    return strm_asm.assemble(source(), L.A7_CODE if base is None else base)


def symbols(base=None):
    from . import strm_asm
    return strm_asm.symbols(source(), L.A7_CODE if base is None else base)


def disasm(blob, base=None):
    from . import strm_asm
    return strm_asm.walk(blob, L.A7_CODE if base is None else base)


def verify(blob, base=None, verbose=False):
    from . import strm_asm
    expected = {getattr(L, k) for k in dir(L)
                if k.isupper() and isinstance(getattr(L, k), int)}
    return strm_asm.verify(blob, L.A7_CODE if base is None else base,
                           L.A7_CODE_SIZE, external=(L.RT_PRNG,),
                           expected=expected, armv4=True, verbose=verbose)


if __name__ == "__main__":
    blob, n = build()
    print("ARM7 player: %d instructions, %d bytes (limit %d)"
          % (n, len(blob), L.A7_CODE_SIZE))
    probs = verify(blob, verbose=True)
    print()
    if probs:
        print("VERIFY FAILED:")
        for p in probs:
            print("  -", p)
    else:
        print("VERIFY OK")
        print("symbols:", ", ".join("%s=%08X" % kv
                                    for kv in sorted(symbols().items())))