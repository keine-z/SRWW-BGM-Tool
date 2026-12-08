# -*- coding: utf-8 -*-
"""STRM 流式播放器：blob 内存布局与硬件常量（ARM7 / ARM9 / builder 共用）。

blob 追加在 arm7.bin 末尾（文件偏移 0x289C0），引导按 arm7_size 整体搬到
0x02380000，因此 blob 先落到装载点 BLOB_LOAD=0x023A89C0。但游戏随后把
0x023A89C0..0x023B4000 当作 ARM7 声音驱动工作区覆写（实测 2s 内完好、10s 已
被指针表覆盖），blob 不能驻留装载点。

解决：crt0 的 scatter 装载器（<0.5s 运行，此时 blob 尚完好）新增第三条描述符，
把整个 blob 从装载点拷到运行地址 BLOB_BASE=0x023C0000 —— ARM7 区、驱动工作区
（止于 0x023B4000）之上、PU guard（0x023E0000）之下的空闲主 RAM。ARM9 堆永远
越过不了 0x02380000 这道硬边界，驱动工作区又定长，故该窗口长期空闲（实测 30s
全零）。主 RAM 共享、两个 CPU 都可执行，双方都从 BLOB_BASE 取指/读写。
"""

# ---- blob 布局 ----
# BLOB_LOAD：引导按 arm7_size 把 blob 装载到的主 RAM 地址（arm7.bin 追加点）。
# BLOB_BASE：scatter 第三条描述符把 blob 拷到的运行地址（空闲 ARM7 区）。
BLOB_LOAD = 0x023A89C0          # = A7_IMG_BASE + arm7_size 原值 0x289C0
BLOB_BASE = 0x023C0000          # 运行地址：驱动工作区之上、guard 之下的空闲主 RAM
A7_CODE = BLOB_BASE + 0x0000
A7_CODE_SIZE = 0x1000
A7_STATE = BLOB_BASE + 0x1000   # ARM7 私有状态，ARM9 不读 -> 无 cache 一致性问题
A7_STATE_SIZE = 0x200
A9_CODE = BLOB_BASE + 0x1200
A9_CODE_SIZE = 0x800
A9_STATE = BLOB_BASE + 0x1A00   # ARM9 私有状态，ARM7 不碰
A9_STATE_SIZE = 0x200
CMD_BASE = BLOB_BASE + 0x2240   # 仅 ARM9 写；32B 对齐，独占 cache line
STATUS_BASE = BLOB_BASE + 0x22A0  # 仅 ARM7 写；32B 对齐，独占 cache line
SONGTAB = BLOB_BASE + 0x22E0    # 64 x 16B，静态 ROM 数据，ARM9 读
SONGTAB_SIZE = 0x400
SONGTAB_COUNT = 64

BUF_A = BLOB_BASE + 0x2740
CHUNK_BYTES = 0x8004            # [4B ADPCM 上下文头][0x8000 数据]

# ---- 音频块几何 ----
# GBATEK: N 个 word 的 ADPCM 样本数 = 8*(N-1)，首 word 是上下文头。
# 换块时轮询间隔约 5.2ms（实测过冲 3.2~4.3ms），SPU 在数据末尾后已回卷到
# 块首重放有声内容，此时硬停即一声低频滴答。故在数据后加一段静音垫，并把
# 循环点指到垫首：回卷后只重放静音，无论多晚停都无声（垫用尽还会继续循环
# 静音）。垫占 BUF 间距的全部余量 0xFC。
SEAM_PAD_WORDS = 63             # 252B，43.9kHz 约 11.5ms
CHUNK_STRIDE = CHUNK_BYTES + 4 * SEAM_PAD_WORDS  # 0x8100
BUF_B = BUF_A + CHUNK_STRIDE
BLOB_END = BUF_B + CHUNK_STRIDE  # 0x023D2940
BLOB_SIZE = BLOB_END - BLOB_BASE

CHUNK_DATA_WORDS = 0x2000       # 数据 8192 word（65536 采样）
CHUNK_WORDS = SEAM_PAD_WORDS    # LEN：循环点之后的静音垫 word 数
CHUNK_PNT = 1 + CHUNK_DATA_WORDS  # PNT：跳过头部与数据，指向静音垫
CHUNK_SAMPLES = 8 * CHUNK_DATA_WORDS  # 65536（垫不计入时基）

# ---- 时基 ----
# TM2 空闲（arm7.bin 中对 0x04000108/0A 零引用），F/1024 自由运行、不开 IRQ。
# F = 33513982Hz（NDS9/NDS7 相同）。SPU 采样时钟 = F/2 = 16756991Hz，
# 每样本 divisor 个时钟；TM2 每 tick = 1024 个 F 时钟 = 512 个 SPU 时钟。
# 故 65536 样本恰好 = 65536*divisor/512 = 128*divisor 个 tick —— 整数，
# 无需除法，且与 SPU 共用同一晶振，长期零漂移。
TM2CNT_L = 0x04000108
TM2CNT_H = 0x0400010A
TM2_START = 0x83                # bit7 start | prescaler=3 (F/1024)，bit6 IRQ=0
TICKS_PER_CHUNK_MUL = 128       # ticksPerChunk = 128 * divisor
TICKS_PER_CHUNK_SHIFT = 7       # lsl #7 == *128，ARM 无硬件除法

# ---- SPU ----
STREAM_CH = 13                  # 优先序表末位（rank 15），占用代价最小
CH_BASE = 0x04000400 + STREAM_CH * 16   # 0x040004D0
LOCK_MASK = 1 << STREAM_CH      # 0x2000
CNT_BASE_VAL = 0x48000000       # format=2(ADPCM)<<29 | repeat=1(Loop)<<27
CNT_START_BYTE = 0xC8           # 写 0x040004D3：start|format2|repeat1
VOL_PAN_MASK = 0x007F007F
PAN_CENTER = 64                 # 0..127，64 = 左右各半音量

# ---- ARM7 驱动函数：image -> runtime ----
# region1 描述符：dst 0x037F8000, src 0x023801B0, copy 0x103A4
A7_IMG_BASE = 0x02380000
A7_SCATTER_SRC = 0x023801B0
A7_RT_BASE = 0x037F8000
A7_REGION1_LEN = 0x103A4


def a7_runtime(img_addr):
    off = img_addr - A7_SCATTER_SRC
    if not (0 <= off < A7_REGION1_LEN):
        raise ValueError("image %08X not in ARM7 scatter region1" % img_addr)
    return A7_RT_BASE + off


RT_PRNG = a7_runtime(0x02387618)            # 0x037FF468 叶子 LCG，必须链式保留
RT_LOCKCHANNEL = a7_runtime(0x02387F80)     # 0x037FFDD0 (mask, which)
RT_UNLOCKCHANNEL = a7_runtime(0x02387F44)   # 0x037FFD94 (mask, which)
RT_HOOK_SITE = a7_runtime(0x023878E8)       # 0x037FF738 主循环里那条 BL

# ---- blob 重定位到空闲主 RAM（scatter 第三条描述符）----
# 装载点 BLOB_LOAD 会被游戏驱动覆写，故在引导早期（<0.5s，blob 尚完好）用
# scatter 第三条描述符把整个 blob 拷到 BLOB_BASE。scatter 头
# {descStart,descEnd,srcBase} 在 image 0x02380198；src 游标跨描述符连续。
# 两条原描述符拷完后游标 = A7_SRC_CURSOR = BLOB_LOAD-0x18；第三条从这里起拷
# A7_COPY_PREFIX+BLOB_SIZE 字节（0x18 是旧描述符表前缀，一并拷到 BLOB_BASE-0x18，
# 无害），使 blob 本体恰好落在 BLOB_BASE。目的地址高于源地址末尾，前向拷贝不
# 重叠。新 3 项描述符表放在 blob 的 padding gap（A9_STATE 尾与 CMD_BASE 之间），
# 装载期地址 A7_DESC_START，不移动任何既有运行时地址。
A7_SCATTER_HDR = 0x02380198     # image 地址：{descStart, descEnd, srcBase}
A7_SRC_CURSOR = BLOB_LOAD - 0x18        # 0x023A89A8 两条原描述符拷完后的 src 游标
A7_DESC_OFF = 0x1C40            # 描述符表在 blob 内的偏移（padding gap）
A7_DESC_START = BLOB_LOAD + A7_DESC_OFF  # 0x023AA600 装载期表地址（scatter 头指向它）
A7_DESC_END = A7_DESC_START + 3 * 12
A7_COPY_PREFIX = 0x18           # 源游标到 blob 本体之间的旧描述符表前缀
A7_BLOB_COPY = A7_COPY_PREFIX + BLOB_SIZE   # 第三条描述符拷贝字节数
A7_BLOB_DST = BLOB_BASE - A7_COPY_PREFIX    # 0x023BFFE8 第三条描述符目的地址
# 原两条描述符（builder 会从 ROM 重读并逐字核对，版本不符即报错）
A7_DESC0 = (0x037F8000, 0x103A4, 0x3A4C)
A7_DESC1 = (0x027E0000, 0x18454, 0x1968)

# ---- ARM9 侧：原函数与钩子点 ----
# BGM 播放槽 0 在 0x020B7540，+4 是 12bit 定点音量（0x7F000 = 127<<12）。
# 游戏的淡入淡出路径 0x0200F648 直接写这个字，所以 builder 给每首流式曲
# 装一个静音 SSEQ：原播放路径照常跑完，播放器结构体正常初始化，所有音量/
# 淡变/停止行为原样保留，ARM9 每帧只把 [0x020B7544]>>12 镜像到流上。
BGM_PLAYER_TABLE = 0x020B7540
BGM_VOL_ADDR = 0x020B7544
VOL_SHIFT = 12
VOL_MAX = 127

A9_FRAME_ORIG = 0x02003314      # 每帧调用，必须先跑（淡变在里面更新）
A9_PLAY_ORIG = 0x0200F280       # BGM 播放（装静音 SSEQ）
A9_STOP_ORIG = 0x0200F2E8       # BGM 停止
SDAT_READ = 0x02025D00          # (fileId, buf, len, offset) -> bytes / -1
# 游戏共享 SDAT FS：全局指针 -> SDAT 基址，文件上下文 = SDAT+0x34。
# refill 守卫读它判断游戏自身是否有读操作在途（见 strm_arm9.a9_refill）。
SDAT_FS_PTR = 0x0220A4EC        # [SDAT_FS_PTR] = SDAT 基址
# 共享 SDAT FS 的字段偏移（相对 SDAT 基址），用于判断游戏自身是否有读操作在途
SDAT_FS_CTX_OFF = 0x34 + 0x0C   # FSFile 状态位（健康空闲 = 0x10）
SDAT_FS_DEV_OFF = 0x34 + 0x08   # FSFile -> device
FS_DEV_FLAGS_OFF = 0x1C         # device 状态位（健康空闲 = 0x07）
FS_DEV_QUEUE_OFF = 0x24         # device 请求队列头（0 = 空）
FS_CTX_BUSY_MASK = 0x45         # bit0 请求在途 | bit2 阻塞等待 | bit6 已完成
FS_DEV_BUSY_MASK = 0x218        # bit9 传输中 | bit4 已启动 | bit3 处理中

# ---- SDK 卡带管理器（真正的卡带互斥锁）----
# 逆向自 0x02034F90 / 0x02034EEC（CARD_LockRom / CARD_UnlockRom）与
# 0x02034D28 / 0x02034D44（忙碌位等待）。任何 ROM 读都会短暂持有该锁；
# 游戏的大块读取任务（地图/演示数据加载）会跨帧持锁。此时若我们的阻塞
# SDAT_READ 进去，会排在游戏任务后面，而 FS 等待循环是关中断轮询的，
# 游戏任务永远拿不到完成条件 -> ARM9 全场停摆（无头复现：流式启动约 2s
# 后 played 冻结、underrun 每帧上涨、导航器 owner=0x43/count=1）。
CART_MGR = 0x0220D560
CART_MGR_OWNER = CART_MGR + 0x08   # 锁持有者；空闲 = 0xFFFFFFFD（mvn #2）
CART_MGR_LOCK = CART_MGR + 0x0C    # 递归持锁计数；0 = 未持有
CART_MGR_BUSY = CART_MGR + 0x114   # bit2 = 传输忙
CART_MGR_OWNER_OFF = 0x08          # 相对 CART_MGR（ARM 的 ldr 偏移）
CART_MGR_LOCK_OFF = 0x0C
CART_MGR_BUSY_OFF = 0x114
CART_MGR_FREE = 0xFFFFFFFD
CART_BUSY_BIT = 0x04
DC_FLUSH = 0x0202D090           # DC_FlushRange(addr,len) 只 clean，不 drain
DC_INVALIDATE = 0x0202D074      # DC_InvalidateRange(addr,len)
DC_DRAIN = 0x0202D0D0           # DC_DrainWriteBuffer()

# ---- 私有卡带读取（绕开游戏 IRQ 驱动的共享 FS，根治存档/读盘卡死）----
# 游戏 SDAT_READ 与存档共用一个中断驱动卡带驱动；流式读取进行中游戏存档 op
# 由 IRQ 撞入会破坏共享完成状态 -> ARM9 永久等待。私有读取关中断+轮询，直接
# 驱动卡带硬件，不碰游戏 FS/管理器。协议逆向自游戏卡带驱动：
#   命令发送器 CART_CMD_SEND：轮询 ROMCTRL bit31 空闲，置 AUXSPICNT，经
#     AUXSPIDATA 发 8 字节命令。读命令 = [0xB7, addr32, 0,0,0]。
#   数据读：写 ROMCTRL = 0xA1000000 | [CART_CFG_PTR]+0x60 启动传输，轮询
#     bit23(就绪) 从 ROM_DATA_ADDR 读字，直到 bit31(忙) 清零。
CART_CMD_SEND = 0x02035E6C      # 游戏卡带命令发送器（ polled 叶子）
AUXSPICNT_ADDR = 0x040001A0     # 卡带 SPI/ROM 控制；bit15 使能、bit13=0 ROM 模式
CART_CFG_PTR = 0x020A648C       # [CART_CFG_PTR] = 卡带配置结构；+0x60 = ROMCTRL 基值
ROM_DATA_ADDR = 0x04100010      # 卡带 ROM 数据读端口（32bit）
CART_ROMCTRL_BASE = 0xA1000000  # 数据读 ROMCTRL 高位（start|CS|...）
CART_ROMCTRL_VAL = 0xA1416657   # 完整数据读配置 = cart_hdr[60h](00416657)|A1000000
CART_TIMEOUT = 0x80000          # 轮询超时迭代数，超时则放弃本块返回 0（防死锁）

HOOK_FRAME = 0x020033C8         # bl 0x02003314，唯一回边 0x020034BC
HOOK_PLAY = 0x02013168          # bl 0x0200F280
HOOK_STOP = 0x0201318C          # bl 0x0200F2E8
HOOK_A7_IMG = 0x023878E8        # arm7.bin 里的 image 地址（运行时 RT_HOOK_SITE）
# 存档/读档函数入口（push {r4-r8,lr}）：r4=0 存档(写)、r4=1 读档(读)。
# 钩住它可在游戏存/读档期间暂停流式，避开共享卡带驱动竞态（卡死根因）。
HOOK_SAVELOAD = 0x02003998      # 原指令 push {r4-r8,lr} = 0xE92D41F0
SAVELOAD_BODY = 0x0200399C      # 原函数 push 之后的函数体（钩子尾跳到此）

# 补丁前必须逐字核对的原指令，防止 ROM 版本对不上
ORIG_WORDS = {
    HOOK_FRAME: 0xEBFFFFD1,
    HOOK_PLAY: 0xEBFFF044,
    HOOK_STOP: 0xEBFFF055,
    HOOK_A7_IMG: 0xEBFFFF4A,
    HOOK_SAVELOAD: 0xE92D41F0,
}

# ---- ARM9 私有状态字段 ----
A9_ACTIVE = 0x00
A9_SONG = 0x04
A9_FILEID = 0x08
A9_NEXTFILL = 0x0C
A9_TOTAL = 0x10
A9_LOOPCHUNK = 0x14
A9_SEQ = 0x18
A9_LASTVOL = 0x1C
A9_FILLA = 0x20
A9_FILLB = 0x24
A9_DIVISOR = 0x28
A9_STREAMOFF = 0x2C
A9_ARMED = 0x30                 # 1 once a9_play has armed HOOK_FRAME + HOOK_STOP
# refill 守卫计数器（ARM9 私有，供实机/无头核对守卫是否生效、是否长时间 stall）
A9_GUARD_SKIP = 0x34            # 因共享 FS 忙而跳过 refill 的总帧数
A9_GUARD_RUN = 0x38             # 当前连续跳过帧数
A9_GUARD_MAX = 0x3C             # 历史最大连续跳过帧数（应远小于 ~180 帧=3s 余量）
# Arming table: builder writes the two replacement BL words here post-assembly
# (a9_stop's address shifts with the arming prologue size, so they cannot be
# compile-time constants). a9_play reads them at runtime. ARM9 never writes
# this cache line, so the bootrom-loaded value is always read coherently.
A9_ARM_FRAME = 0x40             # BL word for HOOK_FRAME -> a9_frame
A9_ARM_STOP = 0x44              # BL word for HOOK_STOP  -> a9_stop
A9_ARM_SAVELOAD = 0x48          # BL word for HOOK_SAVELOAD -> a9_saveload_hook

# ---- DEBUG: cart-bus state recorded at each a9_refill entry (record-only) ----
# The freeze is shared-cart FS re-entrancy during a save; the SDAT-context guard
# never fires because the save drives the cart via a different FS context. These
# capture the actual cart-bus state at the fatal refill entry (last entry wins,
# since the freeze halts further refills). Read after a headless freeze.
ROMCTRL_ADDR = 0x040001A4       # NDS slot1 ROMCTRL; bit31 = transfer busy
CART_MIRROR = 0x027E3FF8        # SDK cart status mirror the read primitive spins on
A9_DBG_ROMCTRL = 0x50
A9_DBG_MIRROR = 0x54
A9_DBG_CTX = 0x58
A9_DBG_DEV = 0x5C
A9_DBG_ENTRIES = 0x60
A9_DBG_CARTACT = 0x64           # [0x0220b448] shared current-cart-op slot
A9_DBG_G460 = 0x68              # [0x0220b460]
A9_DBG_G464 = 0x6C              # [0x0220b464] game save FS context ptr
A9_DBG_B44C = 0x70              # [0x0220b44c] cart manager lock (nonzero=op active)
A9_DBG_CR_ROMCTRL = 0x74        # private read: ROMCTRL right after start write
A9_DBG_CR_WORDS = 0x78          # private read: words read in last block
A9_SL_WASACTIVE = 0x7C          # 1 if stream was active when save/load paused it
A9_PENDING = 0x7C               # 1 = stream start deferred while the cart is busy
A9_SL_FIRED = 0x80              # count of save/load hook invocations (diagnostic)
A9_SL_COOLDOWN = 0x84           # frames to keep stream paused after save/load
A9_DBG_CR_AUX = 0x88            # private read: AUXSPICNT after start write
A9_DBG_CR_STAGE = 0x8C          # private read: 1=wait timeout 2=data timeout 3=done
SL_COOLDOWN_FRAMES = 0          # 0 = resume immediately after save/load returns
CART_ACTIVE_PTR = 0x0220B448    # nonzero while a cart op is active (game FS path)
CART_G460_PTR = 0x0220B460      # game FS globals (save context ptr at +4)
CART_LOCK_PTR = 0x0220B44C      # cart op-submit defers while this is nonzero

# ---- 曲目表条目（16B，SONGTAB + id*16）----
E_FILEID = 0x00                 # u32，0 = 该曲不走流式
E_DATAOFF = 0x04                # u32，chunk0 在 SDAT 文件内的偏移
E_TOTAL = 0x08                  # u16 总块数
E_LOOP = 0x0A                   # u16 循环起点块，0xFFFF = 不循环
E_DIVISOR = 0x0C                # u16 SPU 分频
E_VOL = 0x0E                    # u16 初始音量 0..127
SONG_ENTRY_SIZE = 16
SONG_NO_LOOP = 0xFFFF

# ---- CMD 块字段（仅 ARM9 写）----
# 三条独占 cache line，DC_FlushRange 按地址升序 clean：
#   line0 命令与参数 -> line1 fill 计数 -> line2 序号
# C_SEQ 单独占最后一条 line，保证 ARM7 看到新序号时载荷必定已落到 RAM，
# 不会出现「新 seq + 旧 cmd」的撕裂读。
C_CMD = 0x00
C_SONG = 0x04
C_RATEDIV = 0x08
C_VOL = 0x0C
C_PAN = 0x10
C_TOTAL = 0x14
C_LOOP = 0x18
C_TPC = 0x1C
C_FILLA = 0x20
C_FILLB = 0x24
C_FILEID = 0x28
C_FLAGS = 0x2C
C_SEQ = 0x40
CMD_SIZE = 0x60

CMD_NOP = 0
CMD_START = 1
CMD_STOP = 2
CMD_SETVOL = 3
NO_LOOP = 0xFFFFFFFF

# ---- STATUS 块字段（仅 ARM7 写）----
T_ACK = 0x00
T_STATE = 0x04
T_CURBUF = 0x08
T_CHUNK = 0x0C
T_CONSA = 0x10
T_CONSB = 0x14
T_UNDERRUN = 0x18
T_PLAYED = 0x1C

STATE_IDLE = 0
STATE_PLAYING = 1
STATUS_SIZE = 0x40

# ---- ARM7 私有状态字段 ----
S_PLAYING = 0x04
S_LOCKED = 0x08
S_CURBUF = 0x0C
S_CHUNK = 0x10
S_TICKS = 0x14
S_LASTTM = 0x18
S_TPC = 0x1C
S_TOTAL = 0x20
S_LOOP = 0x24
S_RATEDIV = 0x28
S_VOL = 0x2C
S_PAN = 0x30
S_CONSA = 0x38
S_CONSB = 0x3C
S_UNDERRUN = 0x40
S_PLAYED = 0x44
S_LASTCMD = 0x48
S_CHANNEL = 0x4C
# 切块时序诊断（ARM7 私有，只读采样用）：每次换块记录越过 TPC 的 tick 数，
# 上界即「硬件已回绕、重放块首」的时长；S_POLLS 用于测主循环轮询频率。
S_MAXOVR = 0x50                 # 历史最大切块过冲（TM2 tick，1 tick=1024 F)
S_LASTOVR = 0x54                # 最近一次切块过冲
S_SWITCHES = 0x58               # 成功换块次数
S_POLLS = 0x5C                  # strm_poll 调用总次数


def bl_word(src, dst):
    """ARM 32bit BL 编码；src/dst 都是运行时地址。"""
    off = (dst - (src + 8)) >> 2
    if not (-0x800000 <= off < 0x800000):
        raise ValueError("BL %08X -> %08X out of range" % (src, dst))
    return 0xEB000000 | (off & 0xFFFFFF)


def b_word(src, dst):
    """ARM 32bit B（无链接）编码。用于函数入口钩子：调用方已用 bl 设好 LR，
    入口补丁必须用 B 保留 LR，再用 BL 会二次链接破坏返回地址。"""
    off = (dst - (src + 8)) >> 2
    if not (-0x800000 <= off < 0x800000):
        raise ValueError("B %08X -> %08X out of range" % (src, dst))
    return 0xEA000000 | (off & 0xFFFFFF)


# HOOK_FRAME 与 HOOK_STOP 都不在构建期补丁：blob 数据虽自举即在主 RAM，但
# ARM9 在启动早期对该窗口尚不可执行（MPU/cache 维护之前）。每帧钩子从第一帧
# 就取指、停止钩子在标题曲前的声音初始化里就触发 -> 都会取到脏码黑屏。播放
# 钩子触发得晚（游戏自身 cache 维护之后）所以没事。因此 FRAME/STOP 改由 a9_play
# 首次运行时现场写入（两个字来自 A9_ARM_FRAME/A9_ARM_STOP 表，并整体 invalidate
# I-cache），此前两者保持原指令。构建期只补丁 HOOK_PLAY。


def ticks_per_chunk(divisor):
    return TICKS_PER_CHUNK_MUL * divisor


def spu_divisor(freq):
    return int(round(16756991.0 / freq))


def song_entry(file_id, data_off, total, loop, divisor, vol):
    import struct
    if file_id == 0:
        return b"\0" * SONG_ENTRY_SIZE
    return struct.pack("<IIHHHH", file_id, data_off, total,
                       SONG_NO_LOOP if loop is None else loop,
                       divisor, vol)


def stream_geometry_ok(total, loop):
    """乒乓双缓冲对块数的硬约束。

    块号偶数落 BUF_A、奇数落 BUF_B。ARM7 切块时「先查目标缓冲就绪、后释放
    当前缓冲」，所以相邻两次播放必须落在不同缓冲，否则 ARM7 会切回一个
    ARM9 还没来得及重填的缓冲（听到的是上一块，随后重填又打断正在播的块）。
    末块 total-1 跳回 loop，二者奇偶必须相异 => (total - loop) 为偶数。
    total==1 时只有一块，无法乒乓，只能不循环。
    """
    if total < 1:
        return False
    if loop is None:
        return True
    if not (0 <= loop < total):
        return False
    if total < 2:
        return False
    return (total - loop) % 2 == 0


def _check():
    assert A7_CODE + A7_CODE_SIZE <= A7_STATE
    assert A7_STATE + A7_STATE_SIZE <= A9_CODE
    assert A9_CODE + A9_CODE_SIZE <= A9_STATE
    assert A9_STATE + A9_STATE_SIZE <= CMD_BASE
    assert CMD_BASE % 32 == 0 and STATUS_BASE % 32 == 0
    assert STATUS_BASE == CMD_BASE + CMD_SIZE
    assert CMD_SIZE % 32 == 0
    assert CMD_BASE + CMD_SIZE <= STATUS_BASE
    assert STATUS_BASE + 0x40 <= SONGTAB
    assert SONGTAB + SONGTAB_SIZE <= BUF_A
    assert SONGTAB + SONGTAB_COUNT * SONG_ENTRY_SIZE == SONGTAB + SONGTAB_SIZE
    assert BUF_A % 4 == 0 and BUF_B % 4 == 0
    assert BUF_A + CHUNK_STRIDE == BUF_B
    assert BLOB_END < 0x023E0000, "blob overruns ARM7 region2"
    assert BLOB_LOAD == A7_IMG_BASE + 0x289C0
    assert CHUNK_PNT + CHUNK_WORDS >= 4, "SPU min length is 4 words"
    assert 8 * (CHUNK_PNT + CHUNK_WORDS - 1) == CHUNK_SAMPLES + 8 * SEAM_PAD_WORDS
    assert BGM_VOL_ADDR == BGM_PLAYER_TABLE + 4
    assert A9_STREAMOFF + 4 <= A9_STATE_SIZE
    assert A9_ARMED + 4 <= A9_STATE_SIZE
    assert A9_GUARD_MAX + 4 <= A9_ARM_FRAME, "guard counters must not overlap arming table"
    assert A9_ARM_STOP + 4 <= A9_STATE_SIZE
    assert A9_ARM_STOP + 4 <= A9_DBG_ROMCTRL, "debug fields must not overlap arming table"
    assert A9_ARM_SAVELOAD + 4 <= A9_DBG_ROMCTRL
    assert A9_DBG_CR_WORDS + 4 <= A9_SL_WASACTIVE
    assert A9_DBG_CR_STAGE + 4 <= A9_STATE_SIZE
    assert A9_ARM_FRAME % 32 == 0, "arming table needs its own clean cache line"
    assert A9_ARM_FRAME > A9_ARMED
    assert S_CHANNEL + 4 <= A7_STATE_SIZE
    assert S_POLLS + 4 <= A7_STATE_SIZE
    assert C_TPC + 4 <= 0x20, "command payload must stay in line0"
    assert C_FLAGS + 4 <= 0x40, "fill counters must stay in line1"
    assert C_SEQ % 32 == 0 and C_SEQ + 4 <= CMD_SIZE, "seq needs its own line"
    assert C_SEQ > C_FLAGS, "seq line must be cleaned last"
    assert T_PLAYED + 4 <= 0x40
    assert (1 << TICKS_PER_CHUNK_SHIFT) == TICKS_PER_CHUNK_MUL
    # ARM7 钩子的 BL 必须落在 24bit 有符号范围内（image 与 runtime 同偏移）
    bl_word(RT_HOOK_SITE, A7_CODE)
    # ---- blob 重定位（scatter 第三条描述符）----
    assert A7_SRC_CURSOR == BLOB_LOAD - A7_COPY_PREFIX
    assert A7_SRC_CURSOR + A7_BLOB_COPY == BLOB_LOAD + BLOB_SIZE, "源须恰好覆盖前缀+整个 blob"
    assert A7_BLOB_DST + A7_BLOB_COPY == BLOB_END, "目的须恰好落在 BLOB_BASE..BLOB_END"
    assert A7_BLOB_DST >= BLOB_LOAD + BLOB_SIZE, "目的须在源之后，前向拷贝才不重叠"
    assert BLOB_BASE > BLOB_LOAD
    assert A9_STATE + A9_STATE_SIZE <= BLOB_BASE + A7_DESC_OFF, "描述符表须在 padding gap 内"
    assert BLOB_BASE + A7_DESC_OFF + 3 * 12 <= CMD_BASE
    assert A7_DESC_START % 4 == 0 and A7_BLOB_DST % 4 == 0
    for site, orig in ORIG_WORDS.items():
        if site == HOOK_SAVELOAD:
            assert orig == 0xE92D41F0, "SAVELOAD hook site is not push {r4-r8,lr}"
        else:
            assert (orig >> 24) == 0xEB, "hook site %08X is not a BL" % site


_check()