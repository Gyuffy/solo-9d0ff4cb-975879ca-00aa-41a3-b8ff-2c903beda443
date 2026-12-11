#!/usr/bin/env python3
"""生成本地可复现的合包单演示样本（全部为标准库 + 同目录 ../app/sparse.py）。

输出到 ``samples/merge/``：

  disk-64g.sparse             64 GiB 逻辑盘（total_blks=16,777,216）的 v1.0 镜像，
                              实际数据只有恰好 96 MiB 的 RAW（24,576 块，三段随机数据）
                              加 101 个 FILL 块，其余全是 DONT_CARE 大空洞；文件约 96 MiB。
  raw-96m-retrans.zip         “工位回传好包”：把 disk-64g 用现有拆分器切成 ≤8 MiB 的分片
                              后打成未加密 ZIP，并额外放入两片重传副本（retrans/ 前缀），
                              用于验证乱序 / 重传 / 跨片去重与合回母包逐字节一致。
  conflict-a.sparse /
  conflict-b.sparse /
  conflict.zip                冲突样本：两片都写第 2 号逻辑块但内容不同；conflict.zip 为二者打包。
  bad.zip                     坏 ZIP：把一个合法 ZIP 截断到 1/3，中央目录丢失。
  inner-truncated.sparse      内层截断样本：第 2 个 RAW 块的数据中部被切断。
  inner-truncated.zip        上述截断分片打包成 ZIP（错误项显示为 ZIP!成员名）。
  empty.zip                   空 ZIP：没有任何成员（空包）。
  manifest.json               上述样本的预期事实（块数、冲突块号等），供校验/测试参考。
  README.md                   样本说明与用法。

运行：``python3 tools/make_merge_samples.py``（或运行 ``python3 tools/make_samples.py``
会在基础样本之后一并生成）。
"""

import json
import os
import random
import shutil
import struct
import sys
import tempfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, ".."))
OUT_DIR = os.path.join(ROOT, "samples", "merge")
sys.path.insert(0, os.path.join(ROOT, "app"))

from sparse import (  # noqa: E402
    BLK_SZ,
    CHUNK_HDR_SZ,
    CHUNK_TYPE_DONT_CARE,
    CHUNK_TYPE_FILL,
    CHUNK_TYPE_RAW,
    FILE_HDR_SZ,
    MAGIC,
    split_image,
)

HDR = struct.Struct("<IHHHHIIII")
CHDR = struct.Struct("<HHII")
U32 = struct.Struct("<I")

GIB = 1024 ** 3
LOGICAL_BLKS_64G = 64 * GIB // BLK_SZ          # 16,777,216
RAW_TOTAL_BLOCKS = 96 * 1024 * 1024 // BLK_SZ  # 24,576 = 恰好 96 MiB

# disk-64g.sparse 的布局（块数），合计正好 LOGICAL_BLKS_64G：
#   CARE 1,000,000 / RAW 4,096(16MiB) / CARE 2,000,000 / RAW 8,192(32MiB)
#   / FILL 100(0xDEADBEEF) / CARE 500,000 / RAW 12,288(48MiB)
#   / CARE 3,000,000 / FILL 1(0x11223344) / 尾部 CARE 补足
LAYOUT = [
    ("care", 1_000_000, None),
    ("raw", 4_096, "rng"),
    ("care", 2_000_000, None),
    ("raw", 8_192, "rng"),
    ("fill", 100, 0xDEADBEEF),
    ("care", 500_000, None),
    ("raw", 12_288, "rng"),
    ("care", 3_000_000, None),
    ("fill", 1, 0x11223344),
    ("care", LOGICAL_BLKS_64G - (
        1_000_000 + 4_096 + 2_000_000 + 8_192 + 100 + 500_000
        + 12_288 + 3_000_000 + 1
    ), None),
]
assert sum(n for _, n, _ in LAYOUT) == LOGICAL_BLKS_64G
assert sum(n for k, n, _ in LAYOUT if k == "raw") == RAW_TOTAL_BLOCKS


def build_disk64g(path: str) -> None:
    """流式写出 64 GiB 逻辑盘样本；RAW 数据用确定性伪随机字节，不整块入内存。"""
    rng = random.Random(0x6447_5341)  # "64GS"
    n_chunks = len(LAYOUT)
    with open(path, "wb") as out:
        out.write(HDR.pack(
            MAGIC, 1, 0, FILE_HDR_SZ, CHUNK_HDR_SZ, BLK_SZ,
            LOGICAL_BLKS_64G, n_chunks, 0,
        ))
        for kind, blocks, spec in LAYOUT:
            if kind == "care":
                out.write(CHDR.pack(CHUNK_TYPE_DONT_CARE, 0, blocks, CHUNK_HDR_SZ))
            elif kind == "fill":
                out.write(CHDR.pack(CHUNK_TYPE_FILL, 0, blocks, CHUNK_HDR_SZ + 4))
                out.write(U32.pack(spec))
            else:
                out.write(CHDR.pack(
                    CHUNK_TYPE_RAW, 0, blocks, CHUNK_HDR_SZ + blocks * BLK_SZ
                ))
                remaining = blocks * BLK_SZ
                while remaining:
                    chunk = rng.randbytes(min(1 << 20, remaining))
                    out.write(chunk)
                    remaining -= len(chunk)


def build_conflict_samples(out_dir: str) -> dict:
    """两片 8 逻辑块、都写第 2 块但内容不同的冲突样本。"""
    block_a = (b"conflict-a-block!!" * ((BLK_SZ // 18) + 1))[:BLK_SZ]
    block_b = (b"conflict-b-block!!" * ((BLK_SZ // 18) + 1))[:BLK_SZ]
    assert len(block_a) == BLK_SZ and len(block_b) == BLK_SZ

    def image(block: bytes) -> bytes:
        return b"".join([
            HDR.pack(MAGIC, 1, 0, FILE_HDR_SZ, CHUNK_HDR_SZ, BLK_SZ, 8, 3, 0),
            CHDR.pack(CHUNK_TYPE_DONT_CARE, 0, 2, CHUNK_HDR_SZ),
            CHDR.pack(CHUNK_TYPE_RAW, 0, 1, CHUNK_HDR_SZ + BLK_SZ),
            block,
            CHDR.pack(CHUNK_TYPE_DONT_CARE, 0, 5, CHUNK_HDR_SZ),
        ])

    a_path = os.path.join(out_dir, "conflict-a.sparse")
    b_path = os.path.join(out_dir, "conflict-b.sparse")
    with open(a_path, "wb") as f:
        f.write(image(block_a))
    with open(b_path, "wb") as f:
        f.write(image(block_b))

    zip_path = os.path.join(out_dir, "conflict.zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(a_path, arcname="conflict-a.sparse")
        z.write(b_path, arcname="conflict-b.sparse")
    return {"conflict_block": 2, "conflict_files": ["conflict-a.sparse", "conflict-b.sparse"]}


def build_bad_zip(out_dir: str) -> str:
    """把合法 conflict.zip 截断到 1/3，使 ZIP 中央目录丢失（坏 ZIP）。"""
    src = os.path.join(out_dir, "conflict.zip")
    dst = os.path.join(out_dir, "bad.zip")
    with open(src, "rb") as f:
        data = f.read()
    with open(dst, "wb") as f:
        f.write(data[: max(64, len(data) // 3)])
    return dst


def build_inner_truncated(out_dir: str) -> str:
    """第 2 个 RAW 块（共 2 块）数据中部切断的内层截断样本，并打包成 ZIP。"""
    full = b"".join([
        HDR.pack(MAGIC, 1, 0, FILE_HDR_SZ, CHUNK_HDR_SZ, BLK_SZ, 4, 3, 0),
        # 第 1 块：完整 RAW 1 块
        CHDR.pack(CHUNK_TYPE_RAW, 0, 1, CHUNK_HDR_SZ + BLK_SZ),
        b"\x01" * BLK_SZ,
        # 第 2 块：RAW 2 块的头 + 仅 500 字节数据后切断
        CHDR.pack(CHUNK_TYPE_RAW, 0, 2, CHUNK_HDR_SZ + 2 * BLK_SZ),
        b"\x02" * 500,
        # （第 3 个 CARE 块永远到不了）
        CHDR.pack(CHUNK_TYPE_DONT_CARE, 0, 1, CHUNK_HDR_SZ),
    ])
    # 上面拼接本身就是截断字节流（没有写出剩余数据）；落盘为样本
    sparse_path = os.path.join(out_dir, "inner-truncated.sparse")
    with open(sparse_path, "wb") as f:
        f.write(full)
    zip_path = os.path.join(out_dir, "inner-truncated.zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(sparse_path, arcname="inner-truncated.sparse")
    return sparse_path


def build_empty_zip(out_dir: str) -> str:
    path = os.path.join(out_dir, "empty.zip")
    with zipfile.ZipFile(path, "w"):
        pass
    return path


def build_retrans_zip(big_path: str, out_dir: str) -> tuple[str, list[str]]:
    """用拆分器把 64G 样本切成 ≤8 MiB 分片，连同两片重传副本打成回传 ZIP。"""
    parts_dir = tempfile.mkdtemp(prefix="merge-sample-parts-")
    try:
        result = split_image(big_path, 8 * 1024 * 1024, parts_dir, "disk-64g")
        zip_path = os.path.join(out_dir, "raw-96m-retrans.zip")
        part_names = [p.name for p in result.pieces]
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as z:
            for p in result.pieces:
                z.write(p.path, arcname=p.name)
            # 重传片：第 1 片与中间一片各再传一次（不同成员名、相同字节）
            for p, arc in (
                (result.pieces[0], f"retrans/{result.pieces[0].name.replace('.sparse', '.retrans.sparse')}"),
                (result.pieces[len(result.pieces) // 2],
                 f"retrans/{result.pieces[len(result.pieces) // 2].name.replace('.sparse', '.retrans.sparse')}"),
            ):
                z.write(p.path, arcname=arc)
        return zip_path, part_names
    finally:
        shutil.rmtree(parts_dir, ignore_errors=True)


README = """# 合包单样本

由 `python3 tools/make_merge_samples.py` 生成本目录全部文件（确定性布局，可重复生成）。
这些样本配合网页“合包回传”（`/merge`）或 `tests/test_merge.py` 使用。

| 文件 | 说明 |
| --- | --- |
| `disk-64g.sparse` | 64 GiB 逻辑盘（16,777,216 个 4 KiB 块）的合法 v1.0 镜像；实际 RAW 恰好 96 MiB（24,576 块三段），另有 101 个 FILL 块与多个 GB 级 DONT_CARE 空洞，文件约 96 MiB。 |
| `raw-96m-retrans.zip` | 未加密回传好包：`disk-64g` 经拆分器按 ≤8 MiB 切成的全部分片，外加 `retrans/` 下两片重传副本。整包上传后应得到 24,677 个已写块（24,576 RAW + 101 FILL），且重传覆盖的块计入去重块；下载母包合回后与 `disk-64g.sparse` 对应块逐字节一致。 |
| `conflict-a.sparse` / `conflict-b.sparse` | 冲突对：均为 8 逻辑块，第 2 号块（从 0 开始）写入不同 4096 字节内容。 |
| `conflict.zip` | 上述冲突对打包；整批上传应返回冲突：第 2 块 + 两个成员名，且当批退回、合包单不变。 |
| `bad.zip` | 坏 ZIP：合法 ZIP 被截断到 1/3，中央目录缺失，上传报“ZIP 损坏”。 |
| `inner-truncated.sparse` | 内层截断：第 2 个 RAW 块声明 2 块但数据仅写 500 字节。 |
| `inner-truncated.zip` | 内层截断分片的 ZIP；报错项为 `inner-truncated.zip!inner-truncated.sparse`。 |
| `empty.zip` | 不含任何成员的空 ZIP，报“空包”。 |
| `manifest.json` | 预期事实（块数、RAW 字节、冲突块号等）。 |

内存提示：服务端对接收与下载全程流式、按 4 KiB/1 MiB 缓冲并把块内容落 SQLite，
因此处理 64 GiB 逻辑盘 / 96 MiB RAW 时峰值 RSS 增量很小（设计目标 ≤ 32 MiB）。
"""


def main() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    big = os.path.join(OUT_DIR, "disk-64g.sparse")
    print(f"生成 {big}（64 GiB 逻辑盘，96 MiB RAW）…")
    build_disk64g(big)
    print(f"  大小 {os.path.getsize(big):,} 字节")

    print("生成冲突样本 …")
    facts = build_conflict_samples(OUT_DIR)

    print("生成坏 ZIP / 内层截断 / 空 ZIP …")
    build_bad_zip(OUT_DIR)
    build_inner_truncated(OUT_DIR)
    build_empty_zip(OUT_DIR)

    print("切分 64G 样本并打重传回传 ZIP（约需几秒）…")
    zip_path, part_names = build_retrans_zip(big, OUT_DIR)
    print(f"  {zip_path}（{os.path.getsize(zip_path):,} 字节，{len(part_names)} 个分片 + 2 个重传副本）")

    manifest = {
        "disk-64g.sparse": {
            "total_blks": LOGICAL_BLKS_64G,
            "logical_bytes": LOGICAL_BLKS_64G * BLK_SZ,
            "blk_sz": BLK_SZ,
            "raw_blocks": RAW_TOTAL_BLOCKS,
            "raw_bytes": RAW_TOTAL_BLOCKS * BLK_SZ,
            "fill_blocks": 101,
            "written_blocks": RAW_TOTAL_BLOCKS + 101,
            "layout": [{"kind": k, "blocks": n} for k, n, _ in LAYOUT],
        },
        "raw-96m-retrans.zip": {
            "parts": part_names,
            "retrans_copies": 2,
            "expected_written_blocks": RAW_TOTAL_BLOCKS + 101,
        },
        "conflict": facts,
        "error_samples": ["bad.zip", "inner-truncated.sparse", "inner-truncated.zip", "empty.zip"],
    }
    with open(os.path.join(OUT_DIR, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    with open(os.path.join(OUT_DIR, "README.md"), "w", encoding="utf-8") as f:
        f.write(README)
    print(f"全部合包样本已写入 {OUT_DIR}")


if __name__ == "__main__":
    main()
