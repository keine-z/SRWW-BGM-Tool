# 技术总结：NDS《超级机器人大战W》流式 BGM 引擎「播放替换曲时存档/读盘卡死」修复

> 本文是 2026-11-13 修复工作的完整技术记录，面向以后做**同类 ROM 逆向 / 运行时 Hook / 流式资源替换**任务的人。
> 工程位置：本仓库（SRWW-BGM-Tool）。
> 目标 ROM：《超级机器人大战W》汉化版（GameCode `AS6J`；ROM 不随仓库发布）。

---

## 1. 一句话结论

流式 BGM 的阻塞 `SDAT_READ` 会和游戏自己的大块卡带读取**争用同一个 SDK 卡带管理器锁（`0x0220D560`）**。
游戏持有该锁时，我们的读请求排队在其后；而 SDK 的 FS 完成等待是**关中断轮询**，游戏任务因此永远无法完成 → ARM9 全场停摆。
修复方式：**每次 refill 前检查卡带管理器是否被占用，忙则跳过本帧、下一帧重试**（乒乓缓冲约 3s 余量，跳帧不断音）。

---

## 2. 背景与引擎架构

### 2.1 平台与 ROM 映射

| 项 | 值 |
|---|---|
| 平台 | NDS（ARM9 + ARM7 双核） |
| ROM 头 arm9 映射 | `file=0x4000`，`entry=0x02000800`，`ram=0x02000000`，`size=0xA7238` |
| 静态地址 → 文件偏移 | `offset = 0x4000 + (addr - 0x02000000)` |
| 原 ROM 声明容量 | 64MB（头部 `0x14 = 0x09`），实际 62.8MB |

> **坑**：反汇编基址必须用头部 `0x28`（RAM 地址 `0x02000000`），不能用 `0x24`（入口 `0x02000800`），否则整段错位。

### 2.2 流式播放器（本次修复的对象）

- blob 常驻 `BLOB_BASE = 0x023C0000`，结束 `0x023D2844`；中间夹着 `BUF_A (0x023C2740)` / `BUF_B (0x023CA840)`。
- 每个 chunk = `0x8004` 字节 = `[4B ADPCM 上下文头][0x8000 数据]`，65536 个采样。
- ARM9：每帧钩子把卡带数据读入乒乓缓冲；ARM7：TM2 计时 + SPU 通道 13 按块播放。
- 关键钩子点：

| 钩子 | 地址 | 原指令 | 打补丁时机 |
|---|---|---|---|
| `HOOK_FRAME`（每帧） | `0x020033C8` | `bl 0x02003314` | **运行时**由 `a9_play` 写入（构建期打会黑屏） |
| `HOOK_PLAY`（BGM 播放） | `0x02013168` | `bl 0x0200F280` | 构建期 |
| `HOOK_STOP`（BGM 停止） | `0x0201318C` | `bl 0x0200F2E8` | 运行时 |
| ARM7 主循环 | image `0x023878E8`（运行 `0x037FF738`） | `bl` LCG | 构建期 |

> **经验**：函数**调用点**钩子用 `bl`；函数**入口**钩子必须用 `b`（`b_word()`），否则二次 link 会把 LR 写坏（会跳进 Abort 模式 CPSR 0xd7）。

---

## 3. 问题现象

1. 播放替换曲（流式）时存档 → 游戏卡死（初版就存在）。
2. 读档 / 载入地图 → 同样卡死。
3. 不触发上述操作时不卡；标题曲（非流式槽位）不受影响。

---

## 4. 排查方法论（可复用）

### 4.1 静态：先核对映射，再反汇编

```python
import struct
data = open(rom, 'rb').read()
a9o, a9entry, a9ram, a9size = struct.unpack_from("<IIII", data, 0x20)
# 文件偏移 = a9o + (addr - a9ram)
```

- 用已知指令字校验对齐：`0x02003998 == 0xE92D41F0`（`push {r4-r8,lr}`）、`0x020319DC == 0xE92D40F0`。
- capstone 必须 `md.skipdata = True`，否则遇数据段提前停。

### 4.2 动态：melonDS + GDB stub 只读采样

- melonDS 开 GDB stub（3333），**只用 `read_memory` 采样**；
- **不要调用 `halt()` + `regs()`**——该版本 stub 会直接 `ConnectionResetError`；
- 采样节奏 10Hz 即可：读 `A9_STATE`(0xB0)、`STATUS_BASE`(0x40)、`A7_STATE`、FS/卡带结构；
- 判定卡死：`act=1` 且 `T_PLAYED` 超过 2s 不变、`T_UNDERRUN` 持续上涨。

### 4.3 三个必须记住的坑

1. **`0x04100000` 不是 ROMCTRL**，是 `IPCFIFORECV`（读有副作用）。ROMCTRL = `0x040001A4`，AUXSPICNT = `0x040001A0`。
2. **模拟器退出会重写 `.sav`**。做 A/B 对比必须每次从快照恢复存档，否则第二次跑不到目标场景（会停在标题曲，得到假阳性）。
3. **验证要确认真的进了流式场景**：看 `act=1`、`song` 是目标替换槽、`nf/played` 在动。曾出现「NO STALL」但实际是非流式曲目、`act=0` 的假阳性。

---

## 5. 根因与证据链

### 5.1 SDK 存储栈（逆向结果）

| 层 | 地址 | 说明 |
|---|---|---|
| `SDAT_READ` | `0x02025D00` | (fileId, buf, len, offset)：查 SDAT FAT → 夹取长度 → `FS_SeekFile` → `FS_ReadFile(..., blocking)` |
| 共享 FSFile | `SDAT + 0x34` | 游戏与我们的读**共用同一个上下文** |
| FSFile 状态 | `+0x0C` | bit0 在途 / bit2 阻塞 / bit6 完成（健康空闲 = `0x10`） |
| 设备 | FSFile `+0x08` → `0x0220D3D4`（名 "rom"） | `+0x1C` 状态位、`+0x24` 请求队列头 |
| 阻塞等待 | `0x0203175C` | **关中断**（`0x0202E008`）轮询 `0x202c5f4`，完成后 `0x0202E01C` 恢复 |
| 卡带管理器 | `0x0220D560` | `+0x08` owner（空闲 `0xFFFFFFFD`）、`+0x0C` 递归计数、`+0x114` bit2 传输忙 |
| 锁/解锁 | `0x02034F90` / `0x02034EEC` | `CARD_LockRom` / `CARD_UnlockRom`，仅 ROM 设备 op9 使用 |
| 扇区读 | `0x02035AC0` | 全局缓存结构 `0x0220D560` 邻域，0x200 字节/扇区 |
| 命令发送 | `0x02035E6C` | 轮询 ROMCTRL bit31，发 `0xB7` 命令 |

### 5.2 实测时间线（修复前，`strm_user_fixed.nds`）

```
t=2.59s  游戏启动大块卡带任务：cart owner=0x00000043, count=1, +0x114=0x2F
         游标每 0.3s 前进 0xB00（约 230KB 的连续读取，跨帧持锁）
t=3.79s  我们的 refill 发起 SDAT_READ
         → FSFile 排队在 0x020B7274（= SDAT+0x34），ctx=0x15 / dev=0x17
游戏任务停在 0x022FBB80/0x0003B800 不再前进
ARM9 停在 0x0202E228（空闲循环），played 冻结，underrun 每帧 +29
```

### 5.3 为什么旧守卫无效（重要）

交接文档 5.2 曾记录「refill 入口处 ctx/dev/`0x0220B44C`/ROMCTRL 全空闲」，并据此断言「任何先查再读的守卫都不可能命中」。

这个结论**只对当时检查的字段成立**：

- `0x0220B44C` 是游戏自己的 FS op-submit 锁，**不是**卡带互斥锁；
- 游戏的大块读取走的是**裸卡带任务**（`CARD_LockRom`），不经过 SDAT FS 上下文；
- 真正的互斥锁是 `0x0220D560 + 0x08` 的 owner。

⇒ **教训：判断「资源是否被占用」必须找到真正的锁/所有者字段，代理标志（队列、忙位、另一个锁）在空闲时可能全是不亮的。**

---

## 6. 修复方案

### 6.1 新增叶子例程 `a9_cart_busy`（`srww/strm_arm9.py`）

```asm
@ -> r0 = 1 表示卡带忙（不能发起阻塞读），0 表示安全
a9_cart_busy:
    ldr     r0, ={CART_MGR}
    ldr     r1, [r0, #{CART_MGR_OWNER_OFF}]   @ +0x08
    ldr     r2, ={CART_MGR_FREE}              @ 0xFFFFFFFD
    cmp     r1, r2
    bne     cb_busy
    ldr     r1, [r0, #{CART_MGR_LOCK_OFF}]    @ +0x0C 递归计数
    cmp     r1, #0
    bne     cb_busy
    ldr     r1, [r0, #{CART_MGR_BUSY_OFF}]    @ +0x114
    tst     r1, #{CART_BUSY_BIT}              @ bit2
    bne     cb_busy
    @ 共享 SDAT FS 上下文/设备也必须完全空闲
    ldr     r0, ={SDAT_FS_PTR}
    ldr     r0, [r0]
    cmp     r0, #0
    beq     cb_free
    ldr     r1, [r0, #{SDAT_FS_CTX_OFF}]      @ ctx 状态位
    tst     r1, #{FS_CTX_BUSY_MASK}           @ 0x45
    bne     cb_busy
    ldr     r1, [r0, #{SDAT_FS_DEV_OFF}]
    cmp     r1, #0
    beq     cb_free
    ldr     r2, [r1, #{FS_DEV_FLAGS_OFF}]     @ 0x1C
    tst     r2, #{FS_DEV_BUSY_MASK}           @ 0x218
    bne     cb_busy
    ldr     r2, [r1, #{FS_DEV_QUEUE_OFF}]     @ 0x24 队列头
    cmp     r2, #0
    bne     cb_busy
cb_free:
    mov     r0, #0
    bx      lr
cb_busy:
    mov     r0, #1
    bx      lr
.ltorg
```

约束：叶子函数，只碰 `r0-r3`，不破坏调用方的 `r4-r8`（`A9_STATE`/`CMD` 常驻其中）。

### 6.2 `a9_refill` 入口守卫

```asm
rf_loop:
    bl      a9_cart_busy
    cmp     r0, #0
    bne     rf_busy
    mov     r0, #0
    str     r0, [r4, #{A9_GUARD_RUN}]     @ 连续跳过计数清零
    ...原有填充逻辑...
rf_busy:
    @ A9_GUARD_SKIP +1, A9_GUARD_RUN +1, A9_GUARD_MAX = max(...)
    b       rf_done
```

### 6.3 流启动也要延迟

- `a9_start_stream` 顶部：卡带忙 → 置 `A9_PENDING=1` 直接返回；
- `a9_stream_tick` 顶部：`A9_PENDING` → 卡带空闲后重取曲目表项并重新 `a9_start_stream`；
- `a9_stop_stream`：无条件清 `A9_PENDING`。

### 6.4 新增状态字段（`srww/strm_layout.py`）

| 字段 | 偏移 | 用途 |
|---|---|---|
| `A9_GUARD_SKIP` | 0x34 | 因卡带忙跳过 refill 的总帧数 |
| `A9_GUARD_RUN` | 0x38 | 当前连续跳过帧数 |
| `A9_GUARD_MAX` | 0x3C | 历史最大连续跳过（应远小于约 180 帧 = 3s 余量） |
| `A9_PENDING` | 0x7C | 1 = 启动被延迟，等帧钩子重试 |

新增常量：`CART_MGR`、`CART_MGR_OWNER_OFF/LOCK_OFF/BUSY_OFF`、`CART_MGR_FREE`、`CART_BUSY_BIT`、`SDAT_FS_CTX_OFF/DEV_OFF`、`FS_DEV_FLAGS_OFF/QUEUE_OFF`、`FS_CTX_BUSY_MASK`、`FS_DEV_BUSY_MASK`。

### 6.5 编译校验

```powershell
cd SRWW-BGM-Tool
python -m srww.strm_arm9
# 期望：ARM9 hooks: 457 instructions, 1468 bytes (limit 2048) / VERIFY OK
```

`verify()` 会检查：所有 `ldr` 字面量必须在 `.ltorg` 范围内、`bx r12` 前必须有 `mov lr, pc`、入口约定等。

---

## 7. 验证方法与结果

### 7.1 A/B 设计

1. 准备一个能自动续战到流式场景的存档快照（本次为 song 24 战场景）；
2. 每次运行前**从快照恢复 `.sav`**（模拟器退出会重写存档）；
3. 同一 ROM 名规则（`X.nds` ↔ `X.sav`），同一采样脚本、同一时长。

### 7.2 结果（40s 采样）

| ROM | `played` | `nf` | underrun | 结论 |
|---|---|---|---|---|
| 修复前 `strm_user_fixed.nds` | 停在 2 | 停在 3 | 涨到 4609 | 卡死 |
| 修复后 `strm_user_tool.nds` | 0→18 | 0→20 | 峰值 248 后持平 | 正常，且自动恢复 |
| 修复后（55s 长跑） | 持续增长 | 持续增长 | — | 正常切歌到 song 40 继续播 |

修复版在游戏大块读取期间 `A9_GUARD_SKIP` 累计 1015 次（成串跳过），读取结束后自动续播。

### 7.3 交付物校验

```powershell
python -c "from srww import strm_arm9;print(strm_arm9.build()[0][:32])"
```
确认编译出的 blob 字节序列原样出现在交付 ROM 中（本次偏移 874944），避免「源码改了但 ROM 没重编」。

---

## 8. 已知代价与限制

1. **游戏大块读取期间**（约 1~2s）音乐会在当前块内循环/短暂断续，读取结束即恢复；不再卡死。
2. 修复只覆盖 **ROM 侧（slot-1 卡带驱动）** 的互斥；存档备份芯片（ARM7 SPI）本身是独立通路。
3. **金手指**：重建 ROM 会改变头部 `0x14` 容量、`0x15E` 头部 CRC、FAT/FNT 偏移（GameCode `AS6J` 保持不变）。若所用金手指库按头部 CRC/ROM 尺寸匹配，可能认不出本 ROM。本次未处理。
4. `pad=True` 后 ROM 为 256MB（2 的幂），仅适用于模拟器/烧录卡；真机无此容量卡带。

---

## 9. 关键地址速查

### ARM9 游戏函数

| 地址 | 用途 |
|---|---|
| `0x02003314` | 每帧逻辑（被 `0x020033C8` 调用） |
| `0x0200F280` | BGM 播放 |
| `0x0200F2E8` | BGM 停止 |
| `0x02025D00` | `SDAT_READ` |
| `0x020319DC` | `FS_ReadFile`（单 epilogue `0x02031A5C`） |
| `0x0203175C` | FS 阻塞等待（关中断轮询） |
| `0x0202E008` / `0x0202E01C` | 关中断 / 恢复中断 |
| `0x0202E228` | 空闲等待（卡死时 PC 常停这里） |
| `0x02003998` | 存档/读档相关入口（`push {r4-r8,lr}`） |

### 全局结构

| 地址 | 含义 |
|---|---|
| `0x0220D560` | SDK 卡带管理器 |
| `0x0220D3D4` | FS 设备 "rom" |
| `0x0220A4EC` | `[ptr] = SDAT 基址` |
| `0x020B7540` | BGM 播放槽 0；`+4` 为 12bit 定点音量 |
| `0x023C0000` | 流式引擎 blob 运行地址 |

### 硬件寄存器

| 寄存器 | 地址 | 备注 |
|---|---|---|
| AUXSPICNT | `0x040001A0` | bit15 使能、bit13=0 ROM 模式 |
| ROMCTRL | `0x040001A4` | bit31 忙/起始、bit23 DRQ、bit13 KEY2 |
| ROM 数据口 | `0x04100010` | 32bit |
| TM2 | `0x04000108/0A` | 空闲定时器，F/1024 |
| SPU 通道 13 | `0x040004D0` | 流式专用声道 |

---

## 10. 同类型任务复用手册

### 10.1 排查阶段

1. 先解析 ROM 头，确认 arm9/arm7 映射与入口，用已知指令字校验反汇编对齐。
2. 找**真正的资源所有者字段**：不要只看队列/忙位/其他锁；从加解锁函数反推（本任务由 `CARD_LockRom/UnlockRom` 反推到 `0x0220D560+0x08`）。
3. 用只读采样建立「健康签名」与「卡死签名」两组基线值。
4. 卡死复现要固定存档快照；每次运行前恢复，否则场景不可控。
5. 不要用 `halt()+regs()` 取寄存器（melonDS 该版本会断连）；靠内存状态推断。

### 10.2 设计阶段

1. 守卫条件 = 真正的互斥锁 + 关联上下文/队列，全部空闲才放行。
2. 阻塞操作前先检查；忙则**跳过本次、下一帧重试**，不要在内核等待里自旋。
3. 有缓冲余量才能跳帧：确保 ping-pong 余量 > 游戏单次持锁时长（本任务约 3s）。
4. 启动路径同样要延迟（`PENDING` 标志 + 帧钩子重试），否则开局就会撞锁。
5. 守卫计数器写进状态区（`SKIP/RUN/MAX`），无头/实机都能核对「守卫是否真的生效」。

### 10.3 验证阶段

1. A/B 用**同一存档快照**、**同一采样脚本**、**同一时长**。
2. 至少验证：正常播放、游戏大块读取期间、切歌、长跑。
3. 校验交付 ROM 真的包含新 blob（逐字节比对），不要相信「构建日志说成功」。
4. 结论必须排除假阳性：确认 `act=1`、目标 song、进度计数在动。

---

## 11. 文件与命令速查

### 修改文件

| 文件 | 改动 |
|---|---|
| `srww/strm_arm9.py` | 新增 `a9_cart_busy`；`a9_refill` 守卫；`a9_start_stream` 延迟；`a9_stream_tick` 重试；`a9_stop_stream` 清 pending |
| `srww/strm_layout.py` | 新增卡带管理器/FS 偏移常量、守卫计数与 `A9_PENDING` 字段 |
| `交接文档.md` | 新增 5.5 节（根因修正 + 修复 + 验证结果） |

### 常用命令

```powershell
# 编译并自检 ARM9 blob
python -m srww.strm_arm9

# 用工程 json 重建完整 ROM（开发环境脚本，不随仓库发布）
python diag\strm_build_user.py

# 无头采样（需 melonDS 带 GDB stub，脚本在临时工作区）
python sample_freeze.py <rom.nds> 40     # 播放/卡死判定
python sample_fs.py     <rom.nds> 20     # FS/卡带状态高频采样
python sample_guard.py  <rom.nds> 50     # 守卫计数器 + 卡带锁 + 音量
```

### 诊断脚本（开发期临时工作区，未随仓库发布）

| 脚本 | 作用 |
|---|---|
| `dis_save.py` / `dis_save2.py` | 按头部映射反汇编存档函数 |
| `dis_fs.py` / `dis_issue.py` / `dis_dev.py` | FS 读、请求提交、设备层 |
| `dis_reader.py` / `dump_cart_layer.py` | 卡带扇区读与 CART 层全量反汇编 |
| `dump_full.py` | 全 arm9 反汇编（`skipdata`），输出 `arm9_full.txt` |
| `sample_freeze.py` | 10Hz 采样 + 卡死判定 |
| `sample_fs.py` | FS ctx/dev/queue/ROMCTRL/卡带管理器采样 |
| `sample_guard.py` | 守卫计数、卡带锁、音量、播放进度采样 |
| `dump_fs.py` | 卡死瞬间 dump FS 与卡带全局 |
| `haltprobe.py` | 证明该版本 GDB `halt+regs` 必断连 |
| `repro.sav` | 可复现流式场景的存档快照 |

---

## 12. 后续可选工作

1. 若实机存档仍能复现卡死：把交接文档 9.3 的存档钩子贴回（进函数即暂停、退出后按守卫恢复），与守卫组合使用。
2. 若要消除长读取期间的音频循环：继续攻交接文档 9.4 的私有卡带读取（关中断 + 轮询 DRQ），彻底绕开共享 FS。
3. 金手指适配：若确认是头部 CRC/容量匹配问题，可在构建后选择性恢复 `0x15E` 原值或提供「金手指兼容模式」构建选项（需先确认目标金手指库的匹配规则）。
