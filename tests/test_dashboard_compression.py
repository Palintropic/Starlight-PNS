# tests/test_dashboard_compression.py — 前端静态文件的压缩
#
# 主脚本不压缩时，慢网络上首次打开要多等几秒。压缩只包在静态文件外面：
# API 响应不经过它，实时消息流因此不会被攒着不发。
#
# 运行: python -m unittest tests.test_dashboard_compression -v
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (str(REPO_ROOT), str(REPO_ROOT / "scripts"), str(REPO_ROOT / "tests")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from fastapi.testclient import TestClient  # noqa: E402

from pns.interfaces.app import create_app  # noqa: E402
from pns.interfaces.composition import WorldControlPlane  # noqa: E402
from pns.interfaces.security import DeploymentSettings  # noqa: E402

SCRIPT = "console.log('nightcord');\n" * 2000
GZIP = {"Accept-Encoding": "gzip"}


class DashboardCompressionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        dist = root / "dist"
        (dist / "assets").mkdir(parents=True)
        (dist / "index.html").write_text("<!doctype html><title>PNS</title>", encoding="utf-8")
        (dist / "assets" / "index.js").write_text(SCRIPT, encoding="utf-8")
        (dist / "face.jpg").write_bytes(b"\xff\xd8" + b"\0" * 5000)
        app = create_app(
            WorldControlPlane(root=root / "worlds"),
            settings=DeploymentSettings(mode="development", admin_token=None),
            dashboard_dist=dist,
        )

        # 一个足够大的 API 响应，用来证明压缩没有包到静态文件以外。
        @app.get("/api/big")
        def big():
            return {"text": "x" * 5000}

        # 兜底的静态挂载在最后，新路由要排到它前面才匹配得到。
        app.router.routes.insert(0, app.router.routes.pop())
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_script_is_compressed_and_intact(self):
        res = self.client.get("/assets/index.js", headers=GZIP)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("content-encoding"), "gzip")
        self.assertIn("Accept-Encoding", res.headers.get("vary", ""))
        self.assertEqual(res.text, SCRIPT)

    def test_client_without_gzip_gets_the_plain_file(self):
        res = self.client.get("/assets/index.js", headers={"Accept-Encoding": "identity"})
        self.assertNotIn("content-encoding", res.headers)
        self.assertEqual(res.text, SCRIPT)

    def test_unchanged_file_is_still_answered_with_304(self):
        etag = self.client.get("/assets/index.js", headers=GZIP).headers["etag"]
        res = self.client.get("/assets/index.js", headers={**GZIP, "If-None-Match": etag})
        self.assertEqual(res.status_code, 304)

    def test_images_are_left_alone(self):
        res = self.client.get("/face.jpg", headers=GZIP)
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("content-encoding", res.headers)

    def test_root_still_serves_the_page(self):
        res = self.client.get("/", headers=GZIP)
        self.assertEqual(res.status_code, 200)
        self.assertIn("<title>PNS</title>", res.text)

    def test_api_responses_are_not_compressed(self):
        res = self.client.get("/api/big", headers=GZIP)
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("content-encoding", res.headers)


if __name__ == "__main__":
    unittest.main()
