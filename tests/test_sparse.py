"""sparse.py 的单元测试：校验、分片、回环一致性。"""

import os
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import sparse
from sparse import (
    BLK_SZ,
    CHUNK_HDR_SZ,
    FILE_HDR_SZ,
    KIND_CARE,
    KIND_FILL,
    KIND_RAW,
    MAGIC,
    Item,
    LimitTooSmallError,
    SparseError,
    load_image,
    normalize,
    pack,
    split_image,
)

CHUNK_STRUCT = struct.Struct("<HHII")
HDR_STRUCT = struct.Struct("<IHHHHIIII")


def make_image(chunks, total_blks=None, magic=MAGIC, major=1, minor=0,
               file_hdr_sz=FILE_HDR_SZ, chunk_hdr_sz=CHUNK_HDR_SZ,
               blk_sz=BLK_SZ, checksum=0, total_sz_delta=None, tail=b""):
    """构造 sparse 镜像字节串。chunks: ('raw', data) / ('fill', blocks, val) / ('care', blocks)。"""
    if total_blks is None:
        total_blks = sum(c[1] if c[0] == "care" else (c[1] if c[0] == "fill" else len(c[1]) // BLK_SZ) for c in chunks)
    out = [HDR_STRUCT.pack(magic, major, minor, file_hdr_sz, chunk_hdr_sz,
                           blk_sz, total_blks, len(chunks), checksum)]
    for idx, c in enumerate(chunks):
        if c[0] == "raw":
            data = c[1]
            blocks = len(data) // BLK_SZ
            ctype = 0xCAC1
        elif c[0] == "fill":
            blocks, data, ctype = c[1], struct.pack("<I", c[2]), 0xCAC2
        else:
            blocks, data, ctype = c[1], b"", 0xCAC3
        total = CHUNK_HDR_SZ + len(data)
        if total_sz_delta and total_sz_delta[0] == idx:
            total += total_sz_delta[1]
        out.append(CHUNK_STRUCT.pack(ctype, 0, blocks, total))
        out.append(data)
    out.append(tail)
    return b"".join(out)


def write_tmp(data):
    fd, path = tempfile.mkstemp(suffix=".sparse")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return path


def apply_image(path, total_blks, disk, writes):
    """把镜像应用到 disk（bytearray），writes 记录每块写入次数。"""
    parsed = load_image(path)
    pos = 0
    with open(path, "rb") as f:
        for it in parsed.items:
            if it.kind == KIND_RAW:
                f.seek(it.off)
                data = f.read(it.blocks * BLK_SZ)
                disk[pos * BLK_SZ:(pos + it.blocks) * BLK_SZ] = data
                for b in range(pos, pos + it.blocks):
                    writes[b] += 1
            elif it.kind == KIND_FILL:
                disk[pos * BLK_SZ:(pos + it.blocks) * BLK_SZ] = (
                    struct.pack("<I", it.fill) * (BLK_SZ // 4) * it.blocks
                )
                for b in range(pos, pos + it.blocks):
                    writes[b] += 1
            pos += it.blocks


def check_roundtrip(test, src_path, result, total_blks):
    """校验：每片不超限、可单独读取、逻辑盘相同、数据一致、每块只写一次、跳过保留。"""
    for p in result.pieces:
        test.assertLessEqual(p.size, result.limit, p.name)
        parsed = load_image(p.path)  # 每片可单独读取
        test.assertEqual(parsed.total_blks, total_blks)

    disk_ref = bytearray(b"\xee" * (total_blks * BLK_SZ))
    apply_image(src_path, total_blks, disk_ref, [0] * total_blks)

    disk = bytearray(b"\xee" * (total_blks * BLK_SZ))
    writes = [0] * total_blks
    for p in result.pieces:
        apply_image(p.path, total_blks, disk, writes)

    test.assertEqual(bytes(disk_ref), bytes(disk), "整组写入后数据不一致")
    test.assertTrue(all(w <= 1 for w in writes),
                    f"有块被写了多次: {[i for i, w in enumerate(writes) if w > 1]}")
    for b, w in enumerate(writes):
        if w == 0:  # 跳过的位置保留盘上原值
            test.assertEqual(disk[b * BLK_SZ:(b + 1) * BLK_SZ], b"\xee" * BLK_SZ)


def split_bytes(test, data, limit):
    src = write_tmp(data)
    out_dir = tempfile.mkdtemp()
    result = split_image(src, limit, out_dir, "test")
    return src, result


class ValidationTest(unittest.TestCase):
    def expect_error(self, data, needle):
        path = write_tmp(data)
        try:
            with self.assertRaises(SparseError) as cm:
                load_image(path)
            self.assertIn(needle, str(cm.exception))
        finally:
            os.unlink(path)

    def test_good_image_loads(self):
        path = write_tmp(make_image([("raw", b"\x01" * BLK_SZ), ("care", 2)]))
        parsed = load_image(path)
        self.assertEqual(parsed.total_blks, 3)
        self.assertEqual(len(parsed.items), 2)
        os.unlink(path)

    def test_bad_magic(self):
        self.expect_error(make_image([("care", 1)], magic=0xDEADBEEF), "魔数错误")

    def test_bad_version(self):
        self.expect_error(make_image([("care", 1)], major=2), "版本不支持")

    def test_bad_header_sizes(self):
        self.expect_error(make_image([("care", 1)], file_hdr_sz=30), "头长度不符")

    def test_bad_block_size(self):
        self.expect_error(make_image([("care", 1)], blk_sz=2048), "块大小不符")

    def test_nonzero_checksum(self):
        self.expect_error(make_image([("care", 1)], checksum=12345), "校验和不为零")

    def test_unknown_chunk_type(self):
        img = bytearray(make_image([("care", 1)]))
        img[FILE_HDR_SZ:FILE_HDR_SZ + 2] = struct.pack("<H", 0xCAC4)  # CRC32 块
        self.expect_error(bytes(img), "类型未知")

    def test_chunk_total_sz_mismatch(self):
        self.expect_error(
            make_image([("raw", b"\x00" * BLK_SZ)], total_sz_delta=(0, -4)),
            "长度不符",
        )

    def test_truncated_header(self):
        self.expect_error(make_image([("care", 1)])[:20], "文件头不完整")

    def test_truncated_chunk_header(self):
        self.expect_error(make_image([("care", 1), ("care", 1)])[:30], "文件截断")

    def test_truncated_data(self):
        data = make_image([("raw", b"\x00" * (2 * BLK_SZ))])
        self.expect_error(data[:FILE_HDR_SZ + CHUNK_HDR_SZ + 100], "文件截断")

    def test_trailing_garbage(self):
        self.expect_error(make_image([("care", 1)], tail=b"junk"), "尾部多出")

    def test_block_count_mismatch(self):
        self.expect_error(make_image([("care", 1)], total_blks=5), "块数不符")


class NormalizeTest(unittest.TestCase):
    def test_raw_to_fill_conversion(self):
        pat = struct.pack("<I", 0xA5A5A5A5) * (BLK_SZ // 4)
        data = make_image([
            ("raw", pat * 2),                 # 整段可转 FILL
            ("raw", os.urandom(BLK_SZ)),      # 不可转
            ("raw", b"\x00" * BLK_SZ + pat),  # 半段可转
        ])
        parsed = load_image(write_tmp(data))
        items, runs, blocks = normalize(parsed)
        kinds = [it.kind for it in items]
        self.assertEqual(kinds, [KIND_FILL, KIND_RAW, KIND_FILL, KIND_FILL])
        self.assertEqual(items[0].blocks, 2)
        self.assertEqual(items[0].fill, 0xA5A5A5A5)
        self.assertEqual(items[2].fill, 0x00000000)
        self.assertEqual(items[3].fill, 0xA5A5A5A5)
        self.assertEqual(runs, 3)
        self.assertEqual(blocks, 4)
        os.unlink(parsed.path)

    def test_adjacent_merging(self):
        data = make_image([("care", 2), ("care", 3), ("fill", 1, 7), ("fill", 2, 7)])
        parsed = load_image(write_tmp(data))
        items, _, _ = normalize(parsed)
        self.assertEqual([(it.kind, it.blocks) for it in items],
                         [(KIND_CARE, 5), (KIND_FILL, 3)])
        os.unlink(parsed.path)


class PackTest(unittest.TestCase):
    def test_raw_split_exact_sizes(self):
        # 10 块纯 RAW，上限恰为中间片最小值 4160：首/尾片 4148，中间片 4160
        data = make_image([("raw", os.urandom(10 * BLK_SZ))])
        src, result = split_bytes(self, data, 4160)
        self.assertEqual(len(result.pieces), 10)
        self.assertEqual(result.pieces[0].size, 4148)
        self.assertEqual(result.pieces[-1].size, 4148)
        for p in result.pieces[1:-1]:
            self.assertEqual(p.size, 4160)
        check_roundtrip(self, src, result, 10)

    def test_fill_only_tiny_limit(self):
        # 上限低于一个 RAW 块：全部由 FILL 无损装下
        pat = struct.pack("<I", 0x11223344) * (BLK_SZ // 4)
        data = make_image([
            ("care", 2),
            ("raw", b"\x00" * (2 * BLK_SZ)),
            ("raw", pat),
            ("care", 1),
        ])
        src, result = split_bytes(self, data, 68)
        for p in result.pieces:
            self.assertLessEqual(p.size, 68)
        check_roundtrip(self, src, result, 6)
        # 少 1 字节都装不下
        with self.assertRaises(LimitTooSmallError):
            split_bytes(self, data, 67)

    def test_infeasible_raw(self):
        data = make_image([("care", 1), ("raw", os.urandom(BLK_SZ)), ("care", 1)])
        with self.assertRaises(LimitTooSmallError) as cm:
            split_bytes(self, data, 4159)
        self.assertIn("4160", str(cm.exception))

    def test_single_raw_minimum_limit(self):
        data = make_image([("raw", os.urandom(BLK_SZ))])
        src, result = split_bytes(self, data, 4136)  # 28 + 12 + 4096，无定位块
        self.assertEqual(len(result.pieces), 1)
        check_roundtrip(self, src, result, 1)
        with self.assertRaises(LimitTooSmallError):
            split_bytes(self, data, 4135)

    def test_tiny_limit_rejected(self):
        data = make_image([("care", 1)])
        with self.assertRaises(LimitTooSmallError):
            split_bytes(self, data, 27)

    def test_all_dont_care(self):
        data = make_image([("care", 5)])
        src, result = split_bytes(self, data, 40)
        self.assertEqual(len(result.pieces), 1)
        self.assertEqual(result.pieces[0].size, 40)
        check_roundtrip(self, src, result, 5)
        with self.assertRaises(LimitTooSmallError):
            split_bytes(self, data, 39)

    def test_mixed_image_roundtrip_many_limits(self):
        rnd = os.urandom(BLK_SZ)
        pat = struct.pack("<I", 0xCAFEBABE) * (BLK_SZ // 4)
        data = make_image([
            ("raw", rnd + os.urandom(BLK_SZ)),
            ("fill", 3, 0xDEADBEEF),
            ("care", 4),
            ("raw", b"\x00" * (2 * BLK_SZ)),
            ("raw", pat),
            ("raw", os.urandom(3 * BLK_SZ)),
            ("care", 2),
        ])
        total = 2 + 3 + 4 + 2 + 1 + 3 + 2
        for limit in (4160, 4161, 5000, 8300, 20000, 1 << 20):
            src, result = split_bytes(self, data, limit)
            check_roundtrip(self, src, result, total)

    def test_each_block_written_once_across_pieces(self):
        data = make_image([
            ("raw", os.urandom(4 * BLK_SZ)),
            ("care", 3),
            ("fill", 2, 0x01020304),
            ("raw", os.urandom(2 * BLK_SZ)),
        ])
        src, result = split_bytes(self, data, 4200)
        self.assertGreater(len(result.pieces), 1)
        check_roundtrip(self, src, result, 11)


class SampleFilesTest(unittest.TestCase):
    SAMPLES = os.path.join(os.path.dirname(__file__), "..", "samples")

    def test_good_sample(self):
        path = os.path.join(self.SAMPLES, "good.sparse")
        parsed = load_image(path)
        self.assertEqual(parsed.total_blks, 14)
        self.assertEqual(parsed.total_chunks, 6)
        # 各种上限下都能完整回环
        for limit in (4160, 8192, 1 << 20):
            out_dir = tempfile.mkdtemp()
            result = split_image(path, limit, out_dir, "good")
            check_roundtrip(self, path, result, 14)

    def test_truncated_sample(self):
        path = os.path.join(self.SAMPLES, "good.truncated.sparse")
        with self.assertRaises(SparseError) as cm:
            load_image(path)
        self.assertIn("截断", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
