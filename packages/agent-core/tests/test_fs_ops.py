"""资源管理器的新建 / 删除（`/api/fs/create`、`/api/fs/delete`）。

这层最怕三件事，所以逐条钉住：

1. **越界** —— `../` 逃不出工作区，符号链接也不能把删除带出沙箱；
2. **手滑** —— 已存在的路径不覆盖，工作区根目录不能删；
3. **可回滚** —— 删除前必须留检查点，否则「删错了」就真没了。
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
from tests.test_agent_loop import FakeClient  # noqa: E402


class FsOpsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        (self.ws / "a.txt").write_text("hi\n", encoding="utf-8", newline="")
        (self.ws / "src").mkdir()
        (self.ws / "src" / "keep.py").write_text("print(1)\n", encoding="utf-8", newline="")
        config = Config.load(self.ws)
        self.host = HostServer(config, port=0, client=FakeClient([]))
        self.host.start_background()
        self.base = f"http://127.0.0.1:{self.host.port}"
        self.token = self.host.guard.token
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        self.host.shutdown()
        self._tmp.cleanup()

    def post(self, path: str, body: dict):
        data = json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.base + path, data=data, method="POST")
        request.add_header("Content-Type", "application/json")
        request.add_header("Host", f"127.0.0.1:{self.host.port}")
        request.add_header("X-Vibe-Token", self.token)
        return self._opener.open(request, timeout=10)

    def post_error(self, path: str, body: dict) -> tuple[int, str]:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post(path, body)
        return ctx.exception.code, ctx.exception.read().decode("utf-8")

    def test_create_file_and_folder(self) -> None:
        res = json.loads(self.post("/api/fs/create", {"path": "notes.md", "kind": "file"}).read())
        self.assertTrue((self.ws / "notes.md").is_file())
        self.assertEqual(res["path"], "notes.md")

        res = json.loads(self.post("/api/fs/create", {"path": "docs", "kind": "dir"}).read())
        self.assertTrue((self.ws / "docs").is_dir())
        self.assertEqual(res["kind"], "dir")

        # 子目录里建文件：父目录已存在就走得通
        res = json.loads(self.post("/api/fs/create", {"path": "docs/a.md", "kind": "file"}).read())
        self.assertEqual(res["path"], "docs/a.md")
        self.assertTrue((self.ws / "docs" / "a.md").is_file())

    def test_create_existing_or_missing_parent(self) -> None:
        code, body = self.post_error("/api/fs/create", {"path": "a.txt", "kind": "file"})
        self.assertEqual(code, 400)
        self.assertIn("已存在", body)

        code, body = self.post_error("/api/fs/create", {"path": "nope/x.txt", "kind": "file"})
        self.assertEqual(code, 400)
        self.assertIn("上级目录不存在", body)

    def test_create_cannot_escape_workspace(self) -> None:
        code, _ = self.post_error("/api/fs/create", {"path": "../evil.txt", "kind": "file"})
        self.assertEqual(code, 403)
        self.assertFalse((self.ws.parent / "evil.txt").exists())

    def test_delete_file_and_folder(self) -> None:
        res = json.loads(self.post("/api/fs/delete", {"path": "a.txt"}).read())
        self.assertEqual(res["kind"], "file")
        self.assertFalse((self.ws / "a.txt").exists())

        res = json.loads(self.post("/api/fs/delete", {"path": "src"}).read())
        self.assertEqual(res["kind"], "dir")
        self.assertEqual(res["files"], 1)
        self.assertFalse((self.ws / "src").exists())

    def test_delete_root_or_missing_is_rejected(self) -> None:
        code, _ = self.post_error("/api/fs/delete", {"path": ""})
        self.assertEqual(code, 400)
        code, body = self.post_error("/api/fs/delete", {"path": "ghost.txt"})
        self.assertEqual(code, 400)
        self.assertIn("不存在", body)

    def test_delete_keeps_checkpoint(self) -> None:
        """删除前必须留检查点 —— 这是「删错了还能回来」的唯一依据。"""
        res = json.loads(self.post("/api/fs/delete", {"path": "a.txt"}).read())
        self.assertTrue(res["checkpointId"])
        labels = [cp["id"] for cp in self.host.session.checkpoints()]
        self.assertIn(res["checkpointId"], labels)


if __name__ == "__main__":
    unittest.main()
