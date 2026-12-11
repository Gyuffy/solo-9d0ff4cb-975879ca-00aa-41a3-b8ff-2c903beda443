"""Web 层测试：上传、出片、下载、错误展示。"""

import io
import os
import re
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

os.environ["JOBS_DIR"] = tempfile.mkdtemp(prefix="sparse-test-jobs-")

import app as web
import sparse

SAMPLES = os.path.join(os.path.dirname(__file__), "..", "samples")
GOOD = os.path.join(SAMPLES, "good.sparse")
TRUNCATED = os.path.join(SAMPLES, "good.truncated.sparse")


class WebTest(unittest.TestCase):
    def setUp(self):
        self.client = web.app.test_client()

    def post_file(self, path, limit, filename=None):
        with open(path, "rb") as f:
            data = f.read()
        return self.client.post(
            "/split",
            data={
                "limit": str(limit),
                "image": (io.BytesIO(data), filename or os.path.basename(path)),
            },
            content_type="multipart/form-data",
        )

    def test_index(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("单片字节上限", r.get_data(as_text=True))

    def test_split_good_and_download(self):
        r = self.post_file(GOOD, "8K")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("拆分成功", html)
        self.assertIn("由 RAW 无损转为 FILL", html)

        links = re.findall(r'href="(/jobs/[0-9a-f]{32}/[^"]+)"', html)
        # 分片若干 + 一个 ZIP
        self.assertGreaterEqual(len(links), 2)
        piece_sizes = []
        for link in links:
            resp = self.client.get(link)
            self.assertEqual(resp.status_code, 200)
            self.assertIn("attachment", resp.headers.get("Content-Disposition", ""))
            if link.endswith(".sparse"):
                piece_sizes.append(len(resp.data))
                # 每片都是合法镜像，逻辑盘块数与原件一致
                fd, tmp = tempfile.mkstemp()
                with os.fdopen(fd, "wb") as f:
                    f.write(resp.data)
                parsed = sparse.load_image(tmp)
                self.assertEqual(parsed.total_blks, 14)
                os.unlink(tmp)
        self.assertTrue(all(s <= 8192 for s in piece_sizes))

    def test_split_single_piece(self):
        r = self.post_file(GOOD, "1048576")
        html = r.get_data(as_text=True)
        self.assertIn("共 1 片", html)

    def test_truncated_rejected(self):
        r = self.post_file(TRUNCATED, "8192")
        html = r.get_data(as_text=True)
        self.assertIn("无法出片", html)
        self.assertIn("截断", html)
        self.assertNotIn("/jobs/", html)  # 整组不给下载

    def test_bad_magic_rejected(self):
        with open(GOOD, "rb") as f:
            data = bytearray(f.read())
        data[0:4] = b"\x00\x00\x00\x00"
        r = self.client.post(
            "/split",
            data={"limit": "8192", "image": (io.BytesIO(bytes(data)), "bad.sparse")},
            content_type="multipart/form-data",
        )
        html = r.get_data(as_text=True)
        self.assertIn("魔数错误", html)
        self.assertNotIn("/jobs/", html)

    def test_limit_too_small(self):
        r = self.post_file(GOOD, "100")
        html = r.get_data(as_text=True)
        self.assertIn("无法出片", html)
        self.assertNotIn("/jobs/", html)

    def test_bad_limit_format(self):
        r = self.post_file(GOOD, "abc")
        self.assertIn("限额格式不正确", r.get_data(as_text=True))

    def test_no_file(self):
        r = self.client.post("/split", data={"limit": "8192"})
        self.assertIn("请选择要上传的镜像文件", r.get_data(as_text=True))

    def test_download_guard(self):
        r = self.client.get("/jobs/not-a-job/x.sparse")
        self.assertEqual(r.status_code, 404)
        r = self.client.get("/jobs/" + "0" * 32 + "/../../etc/passwd")
        self.assertEqual(r.status_code, 404)


if __name__ == "__main__":
    unittest.main()
