"""Android sparse 镜像（v1.0）的解析、校验与分片。

输入限定：块大小 4 KiB、文件头校验和为 0 的 v1.0 镜像，
只含 RAW / FILL / DONT_CARE 三种块。

分片规则：
  * 每片都是可单独读取的合法 v1.0 sparse 镜像，逻辑盘大小（total_blks）与原件相同；
  * 每片实际文件大小不超过给定上限；
  * 整组写入同一盘后，原镜像指定的数据在原位置逐字节一致，每块只写一次，
    跳过的位置（DONT_CARE）保留盘上原值；
  * 数据完全由重复 4 字节图案构成的 RAW 段会被无损改写成 FILL，
    因此上限低于一个 RAW 块时，能用 FILL 装下的镜像仍可出片。
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass

MAGIC = 0xED26FF3A
MAJOR_VERSION = 1
MINOR_VERSION = 0
FILE_HDR_SZ = 28
CHUNK_HDR_SZ = 12
BLK_SZ = 4096

CHUNK_TYPE_RAW = 0xCAC1
CHUNK_TYPE_FILL = 0xCAC2
CHUNK_TYPE_DONT_CARE = 0xCAC3

_CHUNK_TYPE_NAMES = {
    CHUNK_TYPE_RAW: "RAW",
    CHUNK_TYPE_FILL: "FILL",
    CHUNK_TYPE_DONT_CARE: "DONT_CARE",
}

KIND_RAW = "raw"
KIND_FILL = "fill"
KIND_CARE = "care"

_KIND_NAMES = {KIND_RAW: "RAW", KIND_FILL: "FILL", KIND_CARE: "DONT_CARE"}

_FILE_HDR = struct.Struct("<IHHHHIIII")
_CHUNK_HDR = struct.Struct("<HHII")
_U32 = struct.Struct("<I")

_COPY_BUF = 1024 * 1024


class SparseError(Exception):
    """镜像不符合输入限定或文件损坏。消息直接展示给页面用户。"""


class LimitTooSmallError(SparseError):
    """单片上限确实装不下任何合法分片方案。"""


@dataclass
class Item:
    """规范化的输出段。RAW 段的数据不读入内存，只记录源文件偏移。"""

    kind: str  # KIND_RAW / KIND_FILL / KIND_CARE
    blocks: int
    fill: int = 0  # kind == KIND_FILL 时的 4 字节填充值
    off: int = 0  # kind == KIND_RAW 时数据在源文件中的偏移

    @property
    def size(self) -> int:
        """该段作为块写入 sparse 文件时占用的字节数。"""
        if self.kind == KIND_RAW:
            return CHUNK_HDR_SZ + self.blocks * BLK_SZ
        if self.kind == KIND_FILL:
            return CHUNK_HDR_SZ + 4
        return CHUNK_HDR_SZ


@dataclass
class ParsedImage:
    path: str
    total_blks: int
    total_chunks: int
    items: list  # 原始块序列（RAW 数据按偏移引用）


@dataclass
class PieceInfo:
    name: str
    path: str
    size: int
    chunks: int
    start_block: int  # 本片第一个被写入的逻辑块
    end_block: int  # 本片最后一个被写入的逻辑块 + 1
    writes: int  # 本片实际写入的块数（RAW/FILL）


@dataclass
class SplitResult:
    pieces: list
    total_blks: int
    logical_bytes: int
    total_chunks: int
    norm_chunks: int
    converted_runs: int
    converted_blocks: int
    limit: int


def load_image(path: str) -> ParsedImage:
    """读取并校验 sparse 镜像，不满足输入限定时抛出 SparseError。"""
    size = os.path.getsize(path)
    items = []
    with open(path, "rb") as f:
        hdr = f.read(FILE_HDR_SZ)
        if len(hdr) < FILE_HDR_SZ:
            raise SparseError(
                f"文件头不完整：v1.0 文件头需要 {FILE_HDR_SZ} 字节，"
                f"实际只有 {len(hdr)} 字节（文件被截断）"
            )
        (
            magic,
            major,
            minor,
            file_hdr_sz,
            chunk_hdr_sz,
            blk_sz,
            total_blks,
            total_chunks,
            checksum,
        ) = _FILE_HDR.unpack(hdr)
        if magic != MAGIC:
            raise SparseError(
                f"魔数错误：期望 0x{MAGIC:08X}，实际 0x{magic:08X}，"
                "这不是 Android sparse 镜像"
            )
        if major != MAJOR_VERSION or minor != MINOR_VERSION:
            raise SparseError(f"版本不支持：v{major}.{minor}（仅支持 v1.0）")
        if file_hdr_sz != FILE_HDR_SZ or chunk_hdr_sz != CHUNK_HDR_SZ:
            raise SparseError(
                f"头长度不符：file_hdr_sz={file_hdr_sz}、chunk_hdr_sz={chunk_hdr_sz}"
                f"（v1.0 应为 {FILE_HDR_SZ} / {CHUNK_HDR_SZ}）"
            )
        if blk_sz != BLK_SZ:
            raise SparseError(f"块大小不符：{blk_sz} 字节（仅支持 {BLK_SZ} 字节）")
        if checksum != 0:
            raise SparseError(
                f"文件头校验和不为零：0x{checksum:08X}（本工具仅处理校验和为 0 的镜像）"
            )

        pos = FILE_HDR_SZ
        for i in range(total_chunks):
            chdr = f.read(CHUNK_HDR_SZ)
            if len(chdr) < CHUNK_HDR_SZ:
                raise SparseError(
                    f"文件截断：第 {i + 1} 个块的块头需要 {CHUNK_HDR_SZ} 字节，"
                    f"文件仅剩 {len(chdr)} 字节"
                )
            ctype, _reserved, chunk_sz, total_sz = _CHUNK_HDR.unpack(chdr)
            if ctype not in _CHUNK_TYPE_NAMES:
                raise SparseError(
                    f"第 {i + 1} 个块类型未知：0x{ctype:04X}"
                    "（仅支持 RAW、FILL、DONT_CARE）"
                )
            if ctype == CHUNK_TYPE_RAW:
                data_sz = chunk_sz * BLK_SZ
            elif ctype == CHUNK_TYPE_FILL:
                data_sz = 4
            else:
                data_sz = 0
            expect = CHUNK_HDR_SZ + data_sz
            if total_sz != expect:
                raise SparseError(
                    f"第 {i + 1} 个块长度不符：块头声明 total_sz={total_sz}，"
                    f"按类型 {_CHUNK_TYPE_NAMES[ctype]} 与块数 {chunk_sz} 计算应为 {expect}"
                )
            if pos + total_sz > size:
                remain = max(size - pos - CHUNK_HDR_SZ, 0)
                raise SparseError(
                    f"文件截断：第 {i + 1} 个块（{_CHUNK_TYPE_NAMES[ctype]}）"
                    f"数据需要 {data_sz} 字节，文件仅剩 {remain} 字节"
                )
            if ctype == CHUNK_TYPE_RAW:
                items.append(Item(KIND_RAW, chunk_sz, off=f.tell()))
                f.seek(data_sz, os.SEEK_CUR)
            elif ctype == CHUNK_TYPE_FILL:
                items.append(Item(KIND_FILL, chunk_sz, fill=_U32.unpack(f.read(4))[0]))
            else:
                items.append(Item(KIND_CARE, chunk_sz))
            pos += total_sz

    if pos < size:
        raise SparseError(f"文件尾部多出 {size - pos} 字节（块列表结束后不应再有数据）")
    covered = sum(it.blocks for it in items)
    if covered != total_blks:
        raise SparseError(
            f"块数不符：所有块合计覆盖 {covered} 个逻辑块，"
            f"文件头声明逻辑盘为 {total_blks} 个块"
        )
    return ParsedImage(path, total_blks, total_chunks, items)


def normalize(parsed: ParsedImage):
    """把整块都是重复 4 字节图案的 RAW 段无损转成 FILL，并合并相邻同类段。

    返回 (items, converted_runs, converted_blocks)。
    """
    items = []
    converted_runs = 0
    converted_blocks = 0

    def push(it: Item) -> None:
        if it.blocks == 0:
            return
        last = items[-1] if items else None
        if last is not None and last.kind == it.kind:
            if it.kind == KIND_CARE:
                last.blocks += it.blocks
                return
            if it.kind == KIND_FILL and last.fill == it.fill:
                last.blocks += it.blocks
                return
            if it.kind == KIND_RAW and last.off + last.blocks * BLK_SZ == it.off:
                last.blocks += it.blocks
                return
        items.append(it)

    with open(parsed.path, "rb") as f:
        for it in parsed.items:
            if it.kind != KIND_RAW:
                push(it)
                continue
            run_kind = None
            run_blocks = 0
            run_fill = 0
            run_off = it.off

            def flush():
                nonlocal converted_runs, converted_blocks
                if run_blocks == 0:
                    return
                if run_kind == KIND_FILL:
                    push(Item(KIND_FILL, run_blocks, fill=run_fill))
                    converted_runs += 1
                    converted_blocks += run_blocks
                else:
                    push(Item(KIND_RAW, run_blocks, off=run_off))

            for b in range(it.blocks):
                f.seek(it.off + b * BLK_SZ)
                buf = f.read(BLK_SZ)
                word = buf[:4]
                fillable = buf == word * (BLK_SZ // 4)
                kind = KIND_FILL if fillable else KIND_RAW
                val = _U32.unpack(word)[0] if fillable else 0
                if run_kind is None:
                    run_kind, run_blocks, run_fill = kind, 1, val
                    run_off = it.off + b * BLK_SZ
                elif kind == run_kind and (kind == KIND_RAW or val == run_fill):
                    run_blocks += 1
                else:
                    flush()
                    run_kind, run_blocks, run_fill = kind, 1, val
                    run_off = it.off + b * BLK_SZ
            flush()
    return items, converted_runs, converted_blocks


@dataclass
class _Piece:
    start: int  # 本片第一个段所在的逻辑块号
    items: list


def _file_size(total_blks: int, start: int, first_kind, last_kind, nbytes: int, nblocks: int) -> int:
    """一片写成 sparse 文件后的精确字节数（含文件头与首尾定位 DONT_CARE）。

    首/尾定位块与相邻的 DONT_CARE 段会合并成一个块。
    """
    n = FILE_HDR_SZ + nbytes
    lead = start > 0
    trail = start + nblocks < total_blks
    if lead:
        n += CHUNK_HDR_SZ
    if trail:
        n += CHUNK_HDR_SZ
    if lead and first_kind == KIND_CARE:
        n -= CHUNK_HDR_SZ
    if trail and last_kind == KIND_CARE:
        n -= CHUNK_HDR_SZ
    return n


def pack(items, total_blks: int, limit: int) -> list:
    """把规范化段序列贪心装进若干片，每片不超过 limit 字节。

    DONT_CARE 段是弹性的：装不下时可被相邻片的首/尾定位块吸收。
    RAW 段可按块边界切开。实在装不下时抛 LimitTooSmallError。
    """
    if limit < FILE_HDR_SZ:
        raise LimitTooSmallError(
            f"单片上限 {limit} 字节连文件头（{FILE_HDR_SZ} 字节）都装不下"
        )
    items = list(items)
    pieces = []
    cur_items = []
    cur_start = 0
    cur_bytes = 0
    cur_blocks = 0
    pos = 0  # 已消费段覆盖到的逻辑块号

    def close_piece():
        nonlocal cur_items, cur_start, cur_bytes, cur_blocks
        pieces.append(_Piece(cur_start, cur_items))
        cur_items = []
        cur_bytes = 0
        cur_blocks = 0
        cur_start = pos

    i = 0
    while i < len(items):
        it = items[i]
        if not cur_items and it.kind == KIND_CARE:
            # 空洞不单独成片：由下一片的首部定位 DONT_CARE 覆盖
            pos += it.blocks
            cur_start = pos
            i += 1
            continue
        first_kind = cur_items[0].kind if cur_items else it.kind
        sz = _file_size(
            total_blks, cur_start, first_kind, it.kind,
            cur_bytes + it.size, cur_blocks + it.blocks,
        )
        if sz <= limit:
            cur_items.append(it)
            cur_bytes += it.size
            cur_blocks += it.blocks
            pos += it.blocks
            i += 1
            continue
        if it.kind == KIND_RAW:
            # 当前片还能装下几个完整块（切开后后面仍有内容，需预留尾部定位块）
            base = FILE_HDR_SZ + cur_bytes + CHUNK_HDR_SZ
            if cur_start > 0:
                base += CHUNK_HDR_SZ
                if cur_items and cur_items[0].kind == KIND_CARE:
                    base -= CHUNK_HDR_SZ
            k = (limit - base - CHUNK_HDR_SZ) // BLK_SZ
            if k >= 1:
                take = min(k, it.blocks)
                cur_items.append(Item(KIND_RAW, take, off=it.off))
                cur_bytes += CHUNK_HDR_SZ + take * BLK_SZ
                cur_blocks += take
                pos += take
                if take < it.blocks:
                    items[i] = Item(KIND_RAW, it.blocks - take, off=it.off + take * BLK_SZ)
                else:
                    i += 1
                continue
            if cur_items:
                close_piece()
                continue
            lead = CHUNK_HDR_SZ if cur_start > 0 else 0
            trail = CHUNK_HDR_SZ if cur_start + 1 < total_blks else 0
            need = FILE_HDR_SZ + lead + CHUNK_HDR_SZ + BLK_SZ + trail
            raise LimitTooSmallError(
                f"第 {i + 1} 个数据段（RAW）装不下：1 个 RAW 块连同文件头与"
                f"定位块至少需要 {need} 字节，当前单片上限 {limit} 字节"
            )
        # FILL / DONT_CARE 装不下
        if cur_items:
            close_piece()
            continue
        lead = CHUNK_HDR_SZ if cur_start > 0 else 0
        trail = CHUNK_HDR_SZ if cur_start + it.blocks < total_blks else 0
        need = FILE_HDR_SZ + lead + it.size + trail
        raise LimitTooSmallError(
            f"第 {i + 1} 个数据段（{_KIND_NAMES[it.kind]}）装不下：连同文件头与"
            f"定位块至少需要 {need} 字节，当前单片上限 {limit} 字节"
        )

    if cur_items:
        close_piece()
    if not pieces:
        # 整盘都是空洞（或空镜像）：出一片仅含定位信息的即可
        only = [Item(KIND_CARE, total_blks)] if total_blks else []
        need = FILE_HDR_SZ + (CHUNK_HDR_SZ if total_blks else 0)
        if need > limit:
            raise LimitTooSmallError(
                f"镜像不含任何数据块，但单片定位信息也需要 {need} 字节，"
                f"当前单片上限 {limit} 字节"
            )
        pieces.append(_Piece(0, only))
    return pieces


def _write_piece(path: str, src_path: str, total_blks: int, piece: _Piece):
    """把一片写成独立的 v1.0 sparse 文件，返回 (文件大小, 块数)。"""
    chunks = []
    if piece.start > 0:
        chunks.append(Item(KIND_CARE, piece.start))
    chunks.extend(piece.items)
    end = piece.start + sum(it.blocks for it in piece.items)
    if end < total_blks:
        chunks.append(Item(KIND_CARE, total_blks - end))
    merged = []
    for c in chunks:
        if merged and c.kind == KIND_CARE and merged[-1].kind == KIND_CARE:
            merged[-1].blocks += c.blocks
        else:
            merged.append(c)

    with open(src_path, "rb") as src, open(path, "wb") as out:
        out.write(
            _FILE_HDR.pack(
                MAGIC, MAJOR_VERSION, MINOR_VERSION, FILE_HDR_SZ, CHUNK_HDR_SZ,
                BLK_SZ, total_blks, len(merged), 0,
            )
        )
        for c in merged:
            if c.kind == KIND_RAW:
                out.write(
                    _CHUNK_HDR.pack(
                        CHUNK_TYPE_RAW, 0, c.blocks, CHUNK_HDR_SZ + c.blocks * BLK_SZ
                    )
                )
                src.seek(c.off)
                remaining = c.blocks * BLK_SZ
                while remaining:
                    buf = src.read(min(_COPY_BUF, remaining))
                    out.write(buf)
                    remaining -= len(buf)
            elif c.kind == KIND_FILL:
                out.write(_CHUNK_HDR.pack(CHUNK_TYPE_FILL, 0, c.blocks, CHUNK_HDR_SZ + 4))
                out.write(_U32.pack(c.fill))
            else:
                out.write(_CHUNK_HDR.pack(CHUNK_TYPE_DONT_CARE, 0, c.blocks, CHUNK_HDR_SZ))
    return os.path.getsize(path), len(merged)


def split_image(src_path: str, limit: int, out_dir: str, base_name: str) -> SplitResult:
    """校验并拆分镜像，把分片写入 out_dir，返回 SplitResult。"""
    parsed = load_image(src_path)
    items, conv_runs, conv_blocks = normalize(parsed)
    pieces = pack(items, parsed.total_blks, limit)

    infos = []
    n = len(pieces)
    for idx, piece in enumerate(pieces):
        name = f"{base_name}.part-{idx + 1:03d}-of-{n:03d}.sparse"
        path = os.path.join(out_dir, name)
        size, nchunks = _write_piece(path, src_path, parsed.total_blks, piece)
        if size > limit:  # 防御性自检，理论上不会发生
            raise SparseError(f"内部错误：分片 {name} 大小 {size} 字节超过上限 {limit}")
        pos = piece.start
        first = last = None
        writes = 0
        for it in piece.items:
            if it.kind != KIND_CARE:
                if first is None:
                    first = pos
                last = pos + it.blocks
                writes += it.blocks
            pos += it.blocks
        infos.append(
            PieceInfo(
                name=name,
                path=path,
                size=size,
                chunks=nchunks,
                start_block=first if first is not None else 0,
                end_block=last if last is not None else 0,
                writes=writes,
            )
        )
    return SplitResult(
        pieces=infos,
        total_blks=parsed.total_blks,
        logical_bytes=parsed.total_blks * BLK_SZ,
        total_chunks=parsed.total_chunks,
        norm_chunks=len(items),
        converted_runs=conv_runs,
        converted_blocks=conv_blocks,
        limit=limit,
    )
