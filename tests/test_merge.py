"""合包单（merge.py + /merge 路由）测试：

覆盖分批接收、跨类型去重、重传、冲突块号/分片名、整批退回、撤片保留、清空、
各类坏样本报错、ZIP、母包规范化与逐字节回环、下载快照隔离、Web API 与表单路由。
"""

import io
import json
import os
import shutil
import struct
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import merge as M
from merge import MergeConflict, MergeError, MergeStore
from sparse import (
    BLK_SZ,
    CHUNK_HDR_SZ,
    FILE_HDR_SZ,
    KIND_FILL,
    KIND_RAW,
    MAGIC,
    SparseError,
    load_image,
    split_image,
)

SAMPLES = os.path.join(os.path.dirname(__file__), "..", "samples")
MERGE_SAMPLES = os.path.join(SAMPLES, "merge")
GOOD = os.path.join(SAMPLES, "good.sparse")
BLK = BLK_SZ

HDR = struct.Struct("<IHHHHIIII")
CHDR = struct.Struct("<HHII")
RAW_T, FILL_T, CARE_T = 0xCAC1, 0xCAC2, 0xCAC3


def make_sparse(chunks, total_blks=None, magic=MAGIC, tail=b"", **hdr_kw):
    """构造 sparse 字节串。chunks: (type, blocks, data)，data 对 FILL 为 4 字节值。"""
    if total_blks is None:
        total_blks = sum(c[1] for c in chunks)
    kw = dict(major=1, minor=0, file_hdr_sz=FILE_HDR_SZ, chunk_hdr_sz=CHUNK_HDR_SZ,
              blk_sz=BLK_SZ, checksum=0)
    kw.update(hdr_kw)
    out = [HDR.pack(magic, kw["major"], kw["minor"], kw["file_hdr_sz"],
                    kw["chunk_hdr_sz"], kw["blk_sz"], total_blks, len(chunks),
                    kw["checksum"])]
    for ctype, blocks, payload in chunks:
        if ctype == FILL_T:
            data = struct.pack("<I", payload)
        else:
            data = payload or b""
        out.append(CHDR.pack(ctype, 0, blocks, CHUNK_HDR_SZ + len(data)))
        out.append(data)
    out.append(tail)
    return b"".join(out)


def write_file(data, suffix=".sparse"):
    fd, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return path


def apply_sparse(path, disk):
    """把 sparse 应用到 bytearray 磁盘，返回 total_blks。"""
    parsed = load_image(path)
    pos = 0
    with open(path, "rb") as f:
        for it in parsed.items:
            if it.kind == KIND_RAW:
                f.seek(it.off)
                disk[pos * BLK_SZ:(pos + it.blocks) * BLK_SZ] = f.read(it.blocks * BLK_SZ)
            elif it.kind == KIND_FILL:
                disk[pos * BLK_SZ:(pos + it.blocks) * BLK_SZ] = (
                    struct.pack("<I", it.fill) * (BLK_SZ // 4) * it.blocks
                )
            pos += it.blocks
    return parsed.total_blks


def block_bytes(pattern):
    return pattern * (BLK_SZ // 4) if isinstance(pattern, int) else pattern


class MergeCoreTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="merge-test-")
        self.store = MergeStore(os.path.join(self.root, "orders"))
        self.oid = self.store.create_order()
        self.order = self.store.get(self.oid)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def add(self, name, data):
        path = write_file(data, suffix=(".zip" if name.endswith(".zip") else ".sparse"))
        return self.order.process_files([(name, path)])

    def test_good_sample_status_and_holes(self):
        r = self.order.process_files([("good.sparse", GOOD)])
        s = r["state"]
        self.assertEqual(s["total_blks"], 14)
        self.assertEqual(s["shard_count"], 1)
        self.assertEqual(s["written_blocks"], 8)   # 2 RAW + 3 FILL + 2 RAW + 1 RAW
        self.assertEqual(s["dedup_blocks"], 0)
        self.assertEqual(s["hole_ranges"], [
            {"start": 5, "end": 8, "blocks": 4},
            {"start": 12, "end": 13, "blocks": 2},
        ])
        self.assertEqual(s["hole_blocks"], 6)

    def test_master_roundtrip_single_shard(self):
        self.order.process_files([("good.sparse", GOOD)])
        master = os.path.join(self.root, "master.sparse")
        self.order.write_master(master)
        m = load_image(master)
        self.assertEqual(m.total_blks, 14)
        # 母包已把两段可转 FILL 的 RAW 转成 FILL，并合并相邻空洞
        self.assertEqual([(it.kind, it.blocks) for it in m.items], [
            (KIND_RAW, 2), (KIND_FILL, 3), ("care", 4),
            (KIND_FILL, 2), (KIND_FILL, 1), ("care", 2),
        ])
        ref = bytearray(b"\xee" * 14 * BLK)
        apply_sparse(GOOD, ref)
        got = bytearray(b"\xee" * 14 * BLK)
        apply_sparse(master, got)
        self.assertEqual(bytes(ref), bytes(got))

    def test_split_pieces_merged_roundtrip(self):
        out_dir = tempfile.mkdtemp(dir=self.root)
        result = split_image(GOOD, 8192, out_dir, "good")
        entries = [(p.name, p.path) for p in result.pieces]
        r = self.order.process_files(entries)
        self.assertEqual(r["state"]["written_blocks"], 8)
        master = os.path.join(self.root, "master.sparse")
        self.order.write_master(master)
        ref = bytearray(b"\xee" * 14 * BLK)
        apply_sparse(GOOD, ref)
        got = bytearray(b"\xee" * 14 * BLK)
        apply_sparse(master, got)
        self.assertEqual(bytes(ref), bytes(got), "拆分包合回写盘须与原件逐字节一致")

    def test_cross_type_dedup_raw_vs_fill(self):
        raw_zero = make_sparse([(RAW_T, 1, b"\x00" * BLK), (CARE_T, 1, b"")], total_blks=2)
        fill_zero = make_sparse([(FILL_T, 1, 0), (CARE_T, 1, b"")], total_blks=2)
        self.add("a-raw.sparse", raw_zero)
        r = self.add("b-fill.sparse", fill_zero)
        s = r["state"]
        self.assertEqual(s["written_blocks"], 1)
        self.assertEqual(s["dedup_blocks"], 1)
        self.assertEqual(s["duplicate_writes"], 1)
        master = os.path.join(self.root, "m.sparse")
        self.order.write_master(master)
        m = load_image(master)
        self.assertEqual([(it.kind, it.blocks, getattr(it, "fill", None)) for it in m.items],
                         [(KIND_FILL, 1, 0), ("care", 1, 0)])

    def test_retransmitted_shard_dedup(self):
        data = open(GOOD, "rb").read()
        r = self.order.process_files([
            ("good.part-001.sparse", write_file(data)),
            ("good.part-001.retrans.sparse", write_file(data)),
        ])
        s = r["state"]
        self.assertEqual(s["shard_count"], 2)
        self.assertEqual(s["written_blocks"], 8)
        self.assertEqual(s["dedup_blocks"], 8)
        self.assertEqual(s["duplicate_writes"], 8)

    def test_conflict_within_batch_rejects_whole_batch(self):
        a = make_sparse([(CARE_T, 2, b""), (RAW_T, 1, b"A" * BLK), (CARE_T, 5, b"")], total_blks=8)
        b = make_sparse([(CARE_T, 2, b""), (RAW_T, 1, b"B" * BLK), (CARE_T, 5, b"")], total_blks=8)
        pa, pb = write_file(a), write_file(b)
        with self.assertRaises(MergeConflict) as cm:
            self.order.process_files([("conflict-a.sparse", pa), ("conflict-b.sparse", pb)])
        conf = cm.exception.conflicts
        self.assertEqual(len(conf), 1)
        self.assertEqual(conf[0]["bn"], 2)
        self.assertIn("conflict-a.sparse", conf[0]["names"])
        self.assertIn("conflict-b.sparse", conf[0]["names"])
        # 整批退回：合包单仍为空
        s = self.order.status()
        self.assertEqual(s["shard_count"], 0)
        self.assertEqual(s["written_blocks"], 0)
        self.assertIsNone(s["total_blks"])

    def test_conflict_across_batches_keeps_previous(self):
        a = make_sparse([(RAW_T, 1, b"A" * BLK), (CARE_T, 7, b"")], total_blks=8)
        b = make_sparse([(RAW_T, 1, b"B" * BLK), (CARE_T, 7, b"")], total_blks=8)
        self.add("a.sparse", a)
        with self.assertRaises(MergeConflict) as cm:
            self.add("b.sparse", b)
        self.assertEqual(cm.exception.conflicts[0]["bn"], 0)
        s = self.order.status()
        self.assertEqual(s["shard_count"], 1)
        self.assertEqual(s["shards"][0]["name"], "a.sparse")

    def test_withdraw_shared_block_retained_by_others(self):
        raw = make_sparse([(RAW_T, 1, b"\x00" * BLK), (CARE_T, 1, b"")], total_blks=2)
        fill = make_sparse([(FILL_T, 1, 0), (CARE_T, 1, b"")], total_blks=2)
        r1 = self.add("raw.sparse", raw)
        r2 = self.add("fill.sparse", fill)
        # 同一块 bn0 被 RAW 与 FILL 跨类型同内容写入 -> 去重
        self.assertEqual(r2["state"]["dedup_blocks"], 1)
        raw_sid = r1["state"]["shards"][0]["id"]
        fill_sid = [s for s in r2["state"]["shards"] if s["name"] == "fill.sparse"][0]["id"]
        # 撤掉 RAW 片：块 0 仍被 FILL 片写过，必须保留
        s = self.order.withdraw(raw_sid)
        self.assertEqual(s["shard_count"], 1)
        self.assertEqual(s["written_blocks"], 1)
        self.assertEqual(s["dedup_blocks"], 0)
        master = os.path.join(self.root, "m.sparse")
        self.order.write_master(master)
        disk = bytearray(b"\xee" * (BLK * 2))
        apply_sparse(master, disk)
        self.assertEqual(disk[:BLK], b"\x00" * BLK)   # FILL 保留的块内容仍在
        self.assertEqual(disk[BLK:], b"\xee" * BLK)    # bn1 是空洞，保留盘上原值
        # 再撤 FILL 片：无分片，状态归零
        s = self.order.withdraw(fill_sid)
        self.assertEqual(s["shard_count"], 0)
        self.assertEqual(s["written_blocks"], 0)
        self.assertIsNone(s["total_blks"])

    def test_withdraw_exclusive_removes_blocks_and_holes_grow(self):
        self.order.process_files([("good.sparse", GOOD)])
        sid = self.order.status()["shards"][0]["id"]
        s = self.order.withdraw(sid)
        self.assertEqual(s["shard_count"], 0)
        self.assertEqual(s["written_blocks"], 0)
        self.assertIsNone(s["total_blks"])

    def test_clear(self):
        self.order.process_files([("good.sparse", GOOD)])
        s = self.order.clear()
        self.assertEqual(s["shard_count"], 0)
        self.assertEqual(s["hole_ranges"], [])

    def test_disk_size_mismatch_rejected(self):
        big = make_sparse([(CARE_T, 10, b"")], total_blks=10)
        small = make_sparse([(CARE_T, 3, b"")], total_blks=3)
        self.add("big.sparse", big)
        with self.assertRaises(MergeError) as cm:
            self.add("small.sparse", small)
        self.assertIn("盘大小不一", str(cm.exception))
        self.assertIn("small.sparse", str(cm.exception))
        self.assertEqual(self.order.status()["shard_count"], 1)

    def test_batch_atomic_good_plus_bad(self):
        bad = b"not a sparse image at all" * 10
        with self.assertRaises(MergeError) as cm:
            self.order.process_files([
                ("good.sparse", GOOD),
                ("bad-magic.sparse", write_file(bad)),
            ])
        self.assertIn("魔数错误", str(cm.exception))
        self.assertEqual(self.order.status()["shard_count"], 0)

    def test_error_cases_named(self):
        cases = [
            ("bad-magic.sparse", make_sparse([(CARE_T, 1, b"")], magic=0xDEADBEEF), "魔数错误"),
            ("truncated.sparse", make_sparse([(RAW_T, 2, b"\x01" * (2 * BLK))])[:400], "截断"),
            ("trailing.sparse", make_sparse([(CARE_T, 1, b"")], tail=b"junk"), "尾部多出"),
            ("count.sparse", make_sparse([(CARE_T, 1, b"")], total_blks=5), "块数不符"),
            ("len.sparse", make_sparse([(RAW_T, 1, b"\x00" * BLK)]).replace(
                CHDR.pack(RAW_T, 0, 1, CHUNK_HDR_SZ + BLK),
                CHDR.pack(RAW_T, 0, 1, CHUNK_HDR_SZ + BLK - 4), 1), "长度不符"),
            ("empty.sparse", b"", "空包"),
        ]
        for name, data, needle in cases:
            with self.subTest(name=name):
                with self.assertRaises(MergeError) as cm:
                    self.add(name, data)
                self.assertIn(needle, str(cm.exception))
                self.assertEqual(cm.exception.item, name)
                self.assertEqual(self.order.status()["shard_count"], 0)

    def test_bad_zip_named(self):
        bad_zip = write_file(b"PK\x03\x04" + b"\x00" * 200, suffix=".zip")
        with self.assertRaises(MergeError) as cm:
            self.order.process_files([("bad.zip", bad_zip)])
        self.assertIn("ZIP 损坏", str(cm.exception))
        self.assertEqual(cm.exception.item, "bad.zip")

    def test_empty_zip(self):
        path = write_file(b"", suffix=".zip")
        with zipfile.ZipFile(path, "w"):
            pass
        with self.assertRaises(MergeError) as cm:
            self.add("empty.zip", open(path, "rb").read())
        self.assertIn("空包", str(cm.exception))

    def test_zip_with_inner_truncated_member(self):
        inner = make_sparse([
            (RAW_T, 1, b"\x01" * BLK),
            (RAW_T, 2, b"\x02" * (2 * BLK)),
            (CARE_T, 1, b""),
        ], total_blks=4)
        trunc = inner[: FILE_HDR_SZ + (CHUNK_HDR_SZ + BLK) + CHUNK_HDR_SZ + 500]
        zip_path = os.path.join(self.root, "inner.zip")
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("inner-truncated.sparse", trunc)
        with self.assertRaises(MergeError) as cm:
            self.order.process_files([("inner.zip", zip_path)])
        self.assertIn("截断", str(cm.exception))
        self.assertIn("inner.zip!inner-truncated.sparse", cm.exception.item)
        self.assertEqual(self.order.status()["shard_count"], 0)

    def test_zip_of_split_pieces_roundtrip(self):
        out_dir = tempfile.mkdtemp(dir=self.root)
        result = split_image(GOOD, 4096 * 3, out_dir, "good")  # 很小的上限，多片
        zip_path = os.path.join(self.root, "parts.zip")
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as z:
            for p in result.pieces:
                z.write(p.path, arcname=p.name)
        r = self.order.process_files([("good-parts.zip", zip_path)])
        self.assertEqual(r["state"]["shard_count"], len(result.pieces))
        master = os.path.join(self.root, "master.zipout.sparse")
        self.order.write_master(master)
        ref = bytearray(b"\xee" * 14 * BLK)
        apply_sparse(GOOD, ref)
        got = bytearray(b"\xee" * 14 * BLK)
        apply_sparse(master, got)
        self.assertEqual(bytes(ref), bytes(got))

    def test_master_snapshot_pinned_during_mutation(self):
        self.order.process_files([("good.sparse", GOOD)])
        gen = self.order.master_pieces()
        header = next(gen)  # 首个块已建立 WAL 只读快照
        self.assertEqual(header[:4], struct.pack("<I", MAGIC))
        self.order.clear()  # 下载途中清空
        rest = b"".join(gen)
        master = os.path.join(self.root, "snapshot.sparse")
        with open(master, "wb") as f:
            f.write(header + rest)
        m = load_image(master)  # 当次输出仍是清空前的完整母包
        self.assertEqual(m.total_blks, 14)
        self.assertEqual(len(m.items), 6)

    def test_unknown_order(self):
        self.assertIsNone(self.store.get("nope"))
        self.assertIsNone(self.store.get("z" * 32))


class MergeWebTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["MERGE_DIR"] = tempfile.mkdtemp(prefix="merge-web-env-")
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
        import app as web
        cls.web = web
        cls._orig_store = web.merge_store
        cls.root = tempfile.mkdtemp(prefix="merge-web-")
        web.merge_store = MergeStore(os.path.join(cls.root, "orders"))
        cls.client = web.app.test_client()

    @classmethod
    def tearDownClass(cls):
        cls.web.merge_store = cls._orig_store
        shutil.rmtree(cls.root, ignore_errors=True)

    def setUp(self):
        self.oid = self.web.merge_store.create_order()

    def _batch(self, files, oid=None, field="files"):
        oid = oid or self.oid
        data = {field: [(io.BytesIO(content), name) for name, content in files]}
        return self.client.post(
            f"/merge/api/orders/{oid}/batches", data=data,
            content_type="multipart/form-data",
        )

    def test_landing_and_workbench_pages(self):
        r = self.client.get("/merge")
        self.assertEqual(r.status_code, 200)
        self.assertIn("新建合包单", r.get_data(as_text=True))
        r2 = self.client.get(f"/merge/{self.oid}")
        self.assertEqual(r2.status_code, 200)
        html = r2.get_data(as_text=True)
        self.assertIn("合包单", html)
        self.assertIn("上传本批", html)
        r3 = self.client.get("/merge/" + "0" * 32)
        self.assertEqual(r3.status_code, 404)

    def test_create_api(self):
        r = self.client.post("/merge/api/orders")
        self.assertEqual(r.status_code, 201)
        oid = r.get_json()["order_id"]
        self.assertRegex(oid, r"^[0-9a-f]{32}$")
        self.assertEqual(self.client.get(f"/merge/api/orders/{oid}").status_code, 200)

    def test_one_shot_upload_api(self):
        with open(GOOD, "rb") as f:
            good_bytes = f.read()
        r = self.client.post(
            "/merge/api/upload",
            data={"files": [(io.BytesIO(good_bytes), "good.sparse")]},
            content_type="multipart/form-data",
        )
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        body = r.get_json()
        self.assertTrue(body["ok"])
        self.assertRegex(body["order_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(body["state"]["written_blocks"], 8)
        # 返回的单号可继续分批操作
        oid = body["order_id"]
        r2 = self._batch([("good.sparse", good_bytes)], oid=oid)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json()["state"]["shard_count"], 2)

    def test_batch_status_master_download_and_withdraw(self):
        with open(GOOD, "rb") as f:
            good_bytes = f.read()
        r = self._batch([("good.sparse", good_bytes)])
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        body = r.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["state"]["written_blocks"], 8)

        r = self.client.get(f"/merge/api/orders/{self.oid}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["state"]["shard_count"], 1)

        r = self.client.get(f"/merge/api/orders/{self.oid}/master")
        self.assertEqual(r.status_code, 200)
        self.assertIn("attachment", r.headers.get("Content-Disposition", ""))
        master_path = write_file(r.data)
        parsed = load_image(master_path)
        self.assertEqual(parsed.total_blks, 14)
        os.unlink(master_path)

        sid = self.client.get(f"/merge/api/orders/{self.oid}").get_json()["state"]["shards"][0]["id"]
        r = self.client.post(f"/merge/api/orders/{self.oid}/shards/{sid}/withdraw")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["state"]["shard_count"], 0)

        r = self.client.get(f"/merge/api/orders/{self.oid}/master")
        self.assertEqual(r.status_code, 400)

    def test_conflict_api_409_and_state_kept(self):
        a = make_sparse([(CARE_T, 2, b""), (RAW_T, 1, b"A" * BLK), (CARE_T, 5, b"")], total_blks=8)
        b = make_sparse([(CARE_T, 2, b""), (RAW_T, 1, b"B" * BLK), (CARE_T, 5, b"")], total_blks=8)
        r = self._batch([("conflict-a.sparse", a), ("conflict-b.sparse", b)])
        self.assertEqual(r.status_code, 409)
        data = r.get_json()
        self.assertFalse(data["ok"])
        self.assertIn("第 2 块", data["error"])
        self.assertIn("conflict-a.sparse", data["error"])
        self.assertIn("conflict-b.sparse", data["error"])
        self.assertEqual(data["conflicts"][0]["bn"], 2)
        self.assertEqual(data["state"]["shard_count"], 0)

    def test_bad_zip_api_400(self):
        r = self._batch([("bad.zip", b"PK\x03\x04" + b"\x00" * 300)])
        self.assertEqual(r.status_code, 400)
        self.assertIn("ZIP 损坏", r.get_json()["error"])

    def test_form_upload_route_html(self):
        with open(GOOD, "rb") as f:
            good_bytes = f.read()
        r = self.client.post(
            f"/merge/{self.oid}/upload",
            data={"files": (io.BytesIO(good_bytes), "good.sparse")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("本批已接收 1 个分片", html)
        self.assertIn("good.sparse", html)

    def test_form_upload_error_renders_workbench(self):
        r = self.client.post(
            f"/merge/{self.oid}/upload",
            data={"files": (io.BytesIO(b"garbage" * 20), "bad.sparse")},
            content_type="multipart/form-data",
        )
        # 与 /split 一致：表单错误以 200 渲染回工作台（JSON API 才用 400/409）
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("魔数错误", html)
        self.assertIn("上传本批", html)  # 工作台仍在，服务未中断

    def test_form_withdraw_and_clear_redirect(self):
        with open(GOOD, "rb") as f:
            good_bytes = f.read()
        self._batch([("good.sparse", good_bytes)])
        sid = self.client.get(f"/merge/api/orders/{self.oid}").get_json()["state"]["shards"][0]["id"]
        r = self.client.post(f"/merge/{self.oid}/withdraw/{sid}")
        self.assertEqual(r.status_code, 303)
        r = self.client.post(f"/merge/{self.oid}/clear")
        self.assertEqual(r.status_code, 303)
        self.assertEqual(
            self.client.get(f"/merge/api/orders/{self.oid}").get_json()["state"]["shard_count"], 0
        )

    def test_missing_order_api_404(self):
        r = self.client.get("/merge/api/orders/" + "a" * 32)
        self.assertEqual(r.status_code, 404)
        r = self.client.get("/merge/" + "a" * 32)
        self.assertEqual(r.status_code, 404)

    def test_create_form_redirect(self):
        r = self.client.post("/merge/create")
        self.assertEqual(r.status_code, 303)
        self.assertRegex(r.headers["Location"], r"/merge/[0-9a-f]{32}")


@unittest.skipUnless(
    os.path.exists(os.path.join(MERGE_SAMPLES, "disk-64g.sparse")),
    "合并样本未生成：运行 python3 tools/make_merge_samples.py",
)
class MergeSampleFilesTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="merge-sample-test-")
        self.store = MergeStore(os.path.join(self.root, "orders"))
        self.oid = self.store.create_order()
        self.order = self.store.get(self.oid)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_disk64g_declares_64g_and_96m_raw(self):
        path = os.path.join(MERGE_SAMPLES, "disk-64g.sparse")
        parsed = load_image(path)
        self.assertEqual(parsed.total_blks, 64 * 1024 * 1024 * 1024 // BLK_SZ)
        raw_bytes = sum(it.blocks * BLK_SZ for it in parsed.items if it.kind == KIND_RAW)
        self.assertEqual(raw_bytes, 96 * 1024 * 1024)

    def test_retrans_zip_merge_matches_source_block_map(self):
        zip_path = os.path.join(MERGE_SAMPLES, "raw-96m-retrans.zip")
        r = self.order.process_files([("raw-96m-retrans.zip", zip_path)])
        s = r["state"]
        # 源盘写入块 = 24576 RAW + 101 FILL
        self.assertEqual(s["written_blocks"], 24576 + 101)
        self.assertGreater(s["dedup_blocks"], 0)  # 含重传片去重
        master = os.path.join(self.root, "big-master.sparse")
        self.order.write_master(master)
        m = load_image(master)
        self.assertEqual(m.total_blks, 64 * 1024 * 1024 * 1024 // BLK_SZ)
        # 母包每个已写块与源镜像对应块逐字节一致
        src = load_image(os.path.join(MERGE_SAMPLES, "disk-64g.sparse"))
        src_map, master_map = {}, {}
        with open(os.path.join(MERGE_SAMPLES, "disk-64g.sparse"), "rb") as f:
            pos = 0
            for it in src.items:
                if it.kind == KIND_RAW:
                    f.seek(it.off)
                    for b in range(it.blocks):
                        src_map[pos + b] = f.read(BLK_SZ)
                elif it.kind == KIND_FILL:
                    blk = struct.pack("<I", it.fill) * (BLK_SZ // 4)
                    for b in range(it.blocks):
                        src_map[pos + b] = blk
                pos += it.blocks
        with open(master, "rb") as f:
            pos = 0
            for it in m.items:
                if it.kind == KIND_RAW:
                    f.seek(it.off)
                    for b in range(it.blocks):
                        master_map[pos + b] = f.read(BLK_SZ)
                elif it.kind == KIND_FILL:
                    blk = struct.pack("<I", it.fill) * (BLK_SZ // 4)
                    for b in range(it.blocks):
                        master_map[pos + b] = blk
                pos += it.blocks
        self.assertEqual(set(src_map), set(master_map))
        for bn, data in src_map.items():
            self.assertEqual(master_map[bn], data, f"块 {bn} 不一致")

    def test_conflict_sample_reports_block_and_names(self):
        with self.assertRaises(MergeConflict) as cm:
            self.order.process_files([("conflict.zip", os.path.join(MERGE_SAMPLES, "conflict.zip"))])
        self.assertTrue(cm.exception.conflicts)
        c = cm.exception.conflicts[0]
        self.assertGreaterEqual(c["bn"], 0)
        self.assertEqual(len(c["names"]), 2)

    def test_bad_zip_sample(self):
        with self.assertRaises(MergeError) as cm:
            self.order.process_files([("bad.zip", os.path.join(MERGE_SAMPLES, "bad.zip"))])
        self.assertIn("ZIP 损坏", str(cm.exception))

    def test_inner_truncated_sample(self):
        with self.assertRaises(MergeError) as cm:
            self.order.process_files([
                ("inner-truncated.sparse", os.path.join(MERGE_SAMPLES, "inner-truncated.sparse"))
            ])
        self.assertIn("截断", str(cm.exception))

    def test_empty_zip_sample(self):
        with self.assertRaises(MergeError) as cm:
            self.order.process_files([("empty.zip", os.path.join(MERGE_SAMPLES, "empty.zip"))])
        self.assertIn("空包", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
