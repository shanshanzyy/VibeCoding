"""任务看板（M35-E5）测试。

看板是**只读投影**：不新增提交 / 执行通道，任务正文一个字符都不外露。

覆盖：
1. 排队位次（pending 按提交顺序 1..n）与按状态计数；
2. 依赖视图：协作开启时读计划快照的 `dependsOn/attempt/maxAttempts`，
   关闭时回 `available:false` + 原因；
3. 产物按路径去重（协作交付记录里的 `files` 是对象列表）；
4. 门控关闭 400，且旧端点 `/api/tasks` 行为不变；
5. `POST /api/tasks/board` 方法探测 405（不新增执行入口）。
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
from agent_core.llm import ChatResponse  # noqa: E402


class _Client:
    def complete(self, prefix, suffix="", max_tokens=None, fim=True):
        return "", "fim"

    def chat(self, messages, tools=None, temperature=None):
        return ChatResponse(content="ok")


class _FakePool:
    """只实现看板用到的只读接口；`shutdown` 让 Session.close 能收尾。"""

    def __init__(self, tasks: list[dict]) -> None:
        self._tasks = tasks
        self.shutdown_called = False

    def list_tasks(self) -> list[dict]:
        return [dict(task) for task in self._tasks]

    def result(self, task_id: str):  # pragma: no cover - 看板不取正文
        return None

    def cancel(self, task_id: str) -> bool:  # pragma: no cover
        return False

    def shutdown(self) -> None:
        self.shutdown_called = True


class _FakeCollaboration:
    def __init__(self, root: Path, project: dict) -> None:
        self.root = root
        self._project = project

    def summaries(self, limit: int = 30):
        return [{"id": self._project["id"]}]

    def get(self, key: str):
        return self._project


TASKS = [
    {"taskId": "t1", "state": "pending"},
    {"taskId": "t2", "state": "running"},
    {"taskId": "t3", "state": "pending"},
    {"taskId": "t4", "state": "succeeded", "summary": "完成"},
    {"taskId": "t5", "state": "failed", "error": "boom"},
    {"taskId": "t6", "state": "cancelled"},
]


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        self.host = HostServer(self._config(), port=0, client=_Client())
        self.host.start_background()
        self.session = self.host.ctx.session
        self.base = f"http://127.0.0.1:{self.host.port}"
        self.token = self.host.guard.token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        self.host.shutdown()
        self._tmp.cleanup()

    def _config(self) -> Config:
        return Config.load(self.ws)

    def _get(self, path: str) -> dict:
        request = urllib.request.Request(self.base + path, method="GET")
        request.add_header("X-Vibe-Token", self.token)
        with self.opener.open(request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))

    def _status(self, method: str, path: str) -> int:
        request = urllib.request.Request(
            self.base + path, data=b"{}", method=method
        )
        request.add_header("Content-Type", "application/json")
        request.add_header("X-Vibe-Token", self.token)
        try:
            with self.opener.open(request, timeout=15):
                return 200
        except urllib.error.HTTPError as exc:
            # 读掉并关闭错误体：保持连接干净，避免 handler 线程挂在 keep-alive 上。
            try:
                exc.read()
            finally:
                exc.close()
            return exc.code


class ClosedGateTests(_Base):
    def test_board_endpoint_requires_gate(self) -> None:
        request = urllib.request.Request(self.base + "/api/tasks/board", method="GET")
        request.add_header("X-Vibe-Token", self.token)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.opener.open(request, timeout=15)
        self.assertEqual(ctx.exception.code, 400)
        try:
            body = json.loads(ctx.exception.read().decode("utf-8"))
        finally:
            ctx.exception.close()
        self.assertIn("VIBE_TASK_BOARD", body["error"])

    def test_old_task_list_unchanged(self) -> None:
        # 关闭态旧端点与改造前逐字节一致：只剩一个空 tasks。
        self.assertEqual(self._get("/api/tasks"), {"tasks": []})


class BoardProjectionTests(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.session.agent.config = Config.load(self.ws, task_board_enabled=True)
        self.session.config = self.session.agent.config
        self.pool = _FakePool(TASKS)
        self.session.tasks = self.pool

    def test_queue_positions_and_counts(self) -> None:
        board = self.session.task_board()
        self.assertTrue(board["enabled"])
        self.assertEqual(board["reason"], "")
        positions = {item["taskId"]: item["queuePosition"] for item in board["tasks"]}
        self.assertEqual(
            positions,
            {"t1": 1, "t2": 0, "t3": 2, "t4": 0, "t5": 0, "t6": 0},
        )
        self.assertEqual(
            board["counts"],
            {
                "pending": 2,
                "running": 1,
                "succeeded": 1,
                "failed": 1,
                "cancelled": 1,
            },
        )

    def test_retry_view_without_prompt(self) -> None:
        board = self.session.task_board()
        retryable = {item["taskId"]: item["retryable"] for item in board["tasks"]}
        self.assertEqual(
            retryable,
            {
                "t1": False,
                "t2": False,
                "t3": False,
                "t4": False,
                "t5": True,
                "t6": True,
            },
        )
        for item in board["tasks"]:
            self.assertFalse(item["promptAvailable"])
            # ADR-006：正文不外露，因此「用原 prompt 重试」的按钮数据不存在。
            self.assertNotIn("prompt", item)

    def test_dependencies_unavailable_without_collaboration(self) -> None:
        board = self.session.task_board()
        self.assertFalse(board["dependencies"]["available"])
        self.assertTrue(board["dependencies"]["reason"])
        self.assertEqual(board["dependencies"]["projects"], [])


class CollaborationBoardTests(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.session.agent.config = Config.load(
            self.ws, task_board_enabled=True, collaboration_enabled=True
        )
        self.session.config = self.session.agent.config
        self.session.tasks = _FakePool(TASKS)
        root = self.ws / ".vibe" / "collaborations"
        applied = root / "applied"
        applied.mkdir(parents=True, exist_ok=True)
        self.project = {
            "id": "p1",
            "state": "succeeded",
            "tasks": [
                {
                    "id": "t1",
                    "role": "dev",
                    "state": "succeeded",
                    "dependsOn": [],
                    "attempt": 1,
                    "maxAttempts": 2,
                },
                {
                    "id": "t2",
                    "role": "qa",
                    "state": "pending",
                    "dependsOn": ["t1"],
                    "attempt": 0,
                    "maxAttempts": 1,
                },
            ],
        }
        self.session.collaboration_service = lambda: _FakeCollaboration(
            root, self.project
        )
        # 真实记录格式：`files` 是对象列表（name/path/status/...）。
        for name, files in (
            ("r1.json", ["a.py", "b.py"]),
            ("r2.json", ["a.py", "c.py"]),
        ):
            record = {"files": [{"name": rel, "status": "new"} for rel in files]}
            (applied / name).write_text(json.dumps(record), encoding="utf-8")

    def test_dependencies_visible_when_collaboration_enabled(self) -> None:
        board = self.session.task_board()
        deps = board["dependencies"]
        self.assertTrue(deps["available"])
        self.assertEqual(deps["reason"], "")
        steps = deps["projects"][0]["steps"]
        self.assertEqual([step["id"] for step in steps], ["t1", "t2"])
        self.assertEqual(steps[1]["dependsOn"], ["t1"])
        self.assertEqual((steps[1]["attempt"], steps[1]["maxAttempts"]), (0, 1))

    def test_outputs_deduplicated_by_path(self) -> None:
        board = self.session.task_board()
        paths = [item["path"] for item in board["outputs"]]
        self.assertEqual(paths, ["a.py", "b.py", "c.py"])
        self.assertTrue(all(item["source"] == "collaboration" for item in board["outputs"]))


class HttpBoardTests(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.session.agent.config = Config.load(self.ws, task_board_enabled=True)
        self.session.config = self.session.agent.config
        self.session.tasks = _FakePool(TASKS)

    def test_board_payload_shape(self) -> None:
        board = self._get("/api/tasks/board")
        self.assertEqual(
            set(board),
            {"enabled", "reason", "tasks", "counts", "dependencies", "outputs"},
        )
        self.assertTrue(board["enabled"])
        self.assertEqual(len(board["tasks"]), len(TASKS))

    def test_post_method_is_rejected(self) -> None:
        # 不新增任何 POST / 执行入口：只读端点只认 GET。
        self.assertEqual(self._status("POST", "/api/tasks/board"), 405)
        # 其它方法走 BaseHTTPRequestHandler 的默认 501；同样不产生执行入口。
        self.assertIn(self._status("PUT", "/api/tasks/board"), (405, 501))


if __name__ == "__main__":
    unittest.main()
