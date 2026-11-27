"""预览反推源码（M35-E3）HTTP 测试。

覆盖：关闭态 400；data-source 命中；id 字符串命中；两者都不命中时
``ok:false`` 并回 DOM 路径；越界路径 403。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.config import Config  # noqa: E402
from agent_core.host.server import HostServer  # noqa: E402


class _Base(unittest.TestCase):
    enabled = True

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        (self.ws / "page.html").write_text(
            '<html>\n<body>\n<div id="target">hi</div>\n</body>\n</html>\n',
            encoding="utf-8",
            newline="",
        )
        (self.ws / "src.py").write_text("a = 1\n", encoding="utf-8", newline="")
        self.host = HostServer(
            Config.load(self.ws, preview_source_map=self.enabled),
            port=0,
        )
        self.host.start_background()
        self.base = f"http://127.0.0.1:{self.host.port}"
        self.token = self.host.guard.token
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({})
        )

    def tearDown(self) -> None:
        self.host.shutdown()
        self._tmp.cleanup()

    def post(self, path: str, body: dict) -> tuple[int, dict]:
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
        )
        request.add_header("Content-Type", "application/json")
        request.add_header("X-Vibe-Token", self.token)
        try:
            with self.opener.open(request, timeout=15) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


class ClosedGateTests(_Base):
    enabled = False

    def test_endpoint_disabled(self) -> None:
        status, body = self.post("/api/preview/resolve", {"path": "page.html"})
        self.assertEqual(status, 400)
        self.assertIn("VIBE_PREVIEW_SOURCE_MAP", body["error"])


class PreviewResolveTests(_Base):
    def test_data_source_hit(self) -> None:
        status, body = self.post(
            "/api/preview/resolve",
            {"path": "page.html", "dataSource": "src.py:7"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["path"], "src.py")
        self.assertEqual(body["line"], 7)
        self.assertEqual(body["method"], "data-source")

    def test_id_match_hit(self) -> None:
        status, body = self.post(
            "/api/preview/resolve",
            {"path": "page.html", "elementId": "target"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["path"], "page.html")
        self.assertEqual(body["line"], 3)
        self.assertEqual(body["method"], "id-match")

    def test_miss_returns_reason_and_dom_path(self) -> None:
        status, body = self.post(
            "/api/preview/resolve",
            {"path": "page.html", "elementId": "missing", "selector": "html>body>div"},
        )
        self.assertEqual(status, 200)
        self.assertFalse(body["ok"])
        self.assertIn("未能定位到源码行", body["reason"])
        self.assertEqual(body["domPath"], "html>body>div")

    def test_traversal_forbidden(self) -> None:
        status, _body = self.post(
            "/api/preview/resolve",
            {"path": "page.html", "dataSource": "../../etc:1"},
        )
        self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()
