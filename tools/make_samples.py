#!/usr/bin/env python3
"""生成演示用样本镜像：

  samples/good.sparse            完好的 v1.0 sparse 镜像，含空洞（DONT_CARE）、
                                 普通 RAW 段，以及可用 FILL 无损表示的 RAW 段；
  samples/good.truncated.sparse  同一镜像的截断副本（在第 4 个块的数据中部切断），
                                 用于演示页面的截断报错。

布局（块大小 4096 字节，共 14 个逻辑块、6 个块）：
  1. RAW       2 块   非重复数据（无法用 FILL 表示）
  2. FILL      3 块   0xDEADBEEF
  3. DONT_CARE 4 块   空洞
  4. RAW       2 块   全 0（可用 FILL 表示）
  5. RAW       1 块   重复 0x11223344（可用 FILL 表示）
  6. DONT_CARE 2 块   空洞
"""

import os
import struct
import sys

MAGIC = 0xED26FF3A
BLK = 4096

RAW, FILL, DONT_CARE = 0xCAC1, 0xCAC2, 0xCAC3

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.normpath(os.path.join(HERE, "..", "samples"))

BLOCK_A = bytes(range(256)) * 16                      # 4096 字节，非 4 字节重复
BLOCK_B = (b"SPARSE-DEMO!" * 342)[:BLK]               # 4096 字节，非 4 字节重复
BLOCK_ZERO = b"\x00" * BLK                            # 可用 FILL 0 表示
BLOCK_PAT = struct.pack("<I", 0x11223344) * (BLK // 4)  # 可用 FILL 0x11223344 表示

CHUNKS = [
    (RAW, 2, BLOCK_A + BLOCK_B),
    (FILL, 3, struct.pack("<I", 0xDEADBEEF)),
    (DONT_CARE, 4, b""),
    (RAW, 2, BLOCK_ZERO * 2),
    (RAW, 1, BLOCK_PAT),
    (DONT_CARE, 2, b""),
]

# 截断点：第 4 个块（RAW 全 0）数据区的正中间
TRUNC_AT = 28 + (12 + 8192) + 16 + 12 + 12 + 4096


def build():
    total_blks = sum(c[1] for c in CHUNKS)
    out = [
        struct.pack(
            "<IHHHHIIII", MAGIC, 1, 0, 28, 12, BLK, total_blks, len(CHUNKS), 0
        )
    ]
    for ctype, blocks, data in CHUNKS:
        out.append(struct.pack("<HHII", ctype, 0, blocks, 12 + len(data)))
        out.append(data)
    return b"".join(out)


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    image = build()
    good = os.path.join(OUT_DIR, "good.sparse")
    trunc = os.path.join(OUT_DIR, "good.truncated.sparse")
    with open(good, "wb") as f:
        f.write(image)
    with open(trunc, "wb") as f:
        f.write(image[:TRUNC_AT])
    print(f"写入 {good}（{len(image)} 字节，14 个逻辑块，6 个块）")
    print(f"写入 {trunc}（{TRUNC_AT} 字节，在第 4 个块的数据中部截断）")

    # 合包单所需的大逻辑盘 / 96 MiB RAW 重传好包 / 冲突 / 坏 ZIP / 内层截断样本
    import make_merge_samples
    make_merge_samples.main()


if __name__ == "__main__":
    sys.exit(main())
