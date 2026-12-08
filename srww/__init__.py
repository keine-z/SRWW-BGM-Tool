# -*- coding: utf-8 -*-
"""SRW W BGM 替换工具核心库。

针对 NDS《超级机器人大战W》(汉化版, gamecode AS6J) 的 SDAT 音频档案变体格式：
- SDAT/INFO/SYMB 使用 u32 偏移表
- SDAT 内部 FAT 每项 16 字节 (offset, size, 0, 0)
- SSEQ/SBNK/SWAR 带标准 0x10 文件头 + "DATA" 块
- 波形记录头 16 字节: [type][loop][rate u16][timer u16][loopStart u16][loopLength u32][predict s16][stepIdx u8][pad]
"""
__version__ = "2.0.0"
