"""本地代码审查（R2）HTTP 层测试：门控、端点行为、互斥、审计纪律、缓存失效。

引擎纯函数已在 test_review_engine.py（R1）锁死；这里只验证 host 层接线：
门控关闭 403、开启后三端点行为、任务执行中 409、审计只记计数不含正文、
diffSha 变化即丢弃旧意见。远端审查（test_remote_review.py）不在本文件范围。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.config import Config  # noqa: E402
from agent_core.host import protocol as P  # noqa: E402
from agent_core.host.server import HostServer  # noqa: E402
from tests.test_agent_loop import FakeClient  # noqa: E402

GIT = shutil.which("git")

# 模型剧本：一个「没问题」的结论。规则若发现 critical，归并层必须压过它。
REVIEW_APPROVE = json.dumps(
    {"verdict": "approve", "confidence": 0.9, "summary": "未发现问题", "findings": []},
    ensure_ascii=False,
)

# 会话改动记录是 difflib 格式（---/+++ 头，无 diff --git 分段头）。
CONFLICT_DIFF = (
    "--- a/a.txt\n"
    "+++ b/a.txt\n"
    "@@ -1 +1,4 @@\n"
    "-hi\n"
    "+<<<<<<< HEAD\n"
    "+x = 1\n"
    "+=======\n"
    "+>>>>>>> branch\n"
)

CLEAN_DIFF = (
    "--- a/a.txt\n"
    "+++ b/a.txt\n"
    "@@ -1 +1 @@\n"
    "-hi\n"
    "+hello\n"
)


class ReviewHttpBase(unittest.TestCase):
    """公共夹具：临时工作区 + 真实 HTTP 服务 + 剧本假模型。"""

    review_enabled = True
    client_steps: list | None = None  # None = 默认一份 approve 剧本

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name).resolve()
        (self.ws / "a.txt").write_text("hi\n", encoding="utf-8", newline="")
        config = Config.load(self.ws, review_enabled=self.review_enabled)
        steps = self.client_steps if self.client_steps is not None else [REVIEW_APPROVE]
        self.client = FakeClient(steps)
        self.host = HostServer(config, port=0, client=self.client)
        self.host.start_background()
        self.addCleanup(self.host.shutdown)
        self.base = f"http://127.0.0.1:{self.host.port}"
        self.token = self.host.guard.token
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def get(self, path: str):
        request = urllib.request.Request(self.base + path)
        request.add_header("X-Vibe-Token", self.token)
        return self._opener.open(request, timeout=10)

    def post(self, path: str, payload: dict):
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Vibe-Token": self.token},
            method="POST",
        )
        return self._opener.open(request, timeout=10)

    def body(self, response) -> dict:
        return json.loads(response.read().decode("utf-8"))

    def record_change(self, rel: str, diff: str, **kwargs) -> None:
        self.host.session.agent.ctx.record_change(path=rel, diff=diff, **kwargs)

    def audit_entries(self, event: str) -> list[dict]:
        path = self.ws / ".vibe" / "audit.jsonl"
        if not path.is_file():
            return []
        entries = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                entry = json.loads(line)
                if entry.get("event") == event:
                    entries.append(entry)
        return entries


class GateClosedTests(ReviewHttpBase):
    """VIBE_REVIEW=0（默认）：三个端点同门 403，不留半开状态。"""

    review_enabled = False

    def test_get_review_forbidden(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/api/review")
        self.assertEqual(ctx.exception.code, 403)

    def test_post_rules_forbidden(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post("/api/review/rules", {"source": "session"})
        self.assertEqual(ctx.exception.code, 403)

    def test_post_model_forbidden(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post("/api/review/model", {"source": "session"})
        self.assertEqual(ctx.exception.code, 403)

    def test_state_reports_disabled(self) -> None:
        with self.get("/api/state") as response:
            data = self.body(response)
        self.assertFalse(data["config"]["reviewEnabled"])


class ReviewSessionTests(ReviewHttpBase):
    """开启后：会话源的三端点行为。"""

    def test_get_returns_cache_without_running_checks(self) -> None:
        self.record_change("a.txt", CONFLICT_DIFF, added=4, removed=1)
        with self.get("/api/review") as response:
            data = self.body(response)
        self.assertTrue(data["enabled"])
        self.assertTrue(data["available"])
        self.assertEqual(data["source"], "session")
        self.assertEqual(data["files"], 1)
        self.assertEqual(data["paths"], ["a.txt"])
        self.assertTrue(data["diffSha"])
        self.assertIsNone(data["rules"])
        self.assertIsNone(data["model"])
        # GET 只读缓存，绝不触发模型调用。
        self.assertEqual(self.client.seen_messages, [])

    def test_rules_find_conflict_and_cache(self) -> None:
        self.record_change("a.txt", CONFLICT_DIFF, added=4, removed=1)
        with self.post("/api/review/rules", {"source": "session"}) as response:
            data = self.body(response)
        self.assertEqual(data["files"], 1)
        rules = [f for f in data["findings"] if f["rule"] == "conflict-marker"]
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["severity"], "critical")
        self.assertEqual(rules[0]["path"], "a.txt")
        self.assertEqual(self.client.seen_messages, [])  # 规则端点不调模型
        with self.get("/api/review") as response:
            state = self.body(response)
        self.assertIsNotNone(state["rules"])
        self.assertEqual(state["diffSha"], data["diffSha"])
        self.assertIsNone(state["model"])

    def test_model_verdict_rules_force_block(self) -> None:
        """模型说 approve，但规则 critical 必须把结论压成 block。"""
        self.record_change("a.txt", CONFLICT_DIFF, added=4, removed=1)
        with self.post("/api/review/model", {"source": "session"}) as response:
            data = self.body(response)
        model = data["model"]
        self.assertEqual(model["verdict"], "block")
        self.assertTrue(any("critical" in reason for reason in model["reasons"]))
        self.assertTrue(any(f["source"] == "rule" for f in model["findings"]))
        self.assertEqual(model["reviewedPaths"], ["a.txt"])
        # 模型调用不带对话历史：只有 system + user 两条审查消息。
        self.assertEqual(len(self.client.seen_messages), 1)
        messages = self.client.seen_messages[0]
        self.assertEqual([m["role"] for m in messages], ["system", "user"])
        with self.get("/api/review") as response:
            state = self.body(response)
        self.assertIsNotNone(state["model"])
        self.assertIsNotNone(state["rules"])

    def test_model_clean_change_approves(self) -> None:
        (self.ws / "a.txt").write_text("hello\n", encoding="utf-8", newline="")
        self.record_change("a.txt", CLEAN_DIFF, added=1, removed=1)
        with self.post("/api/review/model", {"source": "session"}) as response:
            data = self.body(response)
        self.assertEqual(data["model"]["verdict"], "approve")
        self.assertFalse(data["model"]["needsHuman"])
        self.assertEqual(data["model"]["findings"], [])

    def test_busy_task_rejects_review(self) -> None:
        session = self.host.session
        with session._lock:
            session._state = P.STATE_RUNNING
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.post("/api/review/rules", {"source": "session"})
            self.assertEqual(ctx.exception.code, 409)
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.post("/api/review/model", {"source": "session"})
            self.assertEqual(ctx.exception.code, 409)
        finally:
            with session._lock:
                session._state = P.STATE_IDLE

    def test_diffsha_change_invalidates_cache(self) -> None:
        self.record_change("a.txt", CONFLICT_DIFF, added=4, removed=1)
        with self.post("/api/review/rules", {"source": "session"}) as response:
            first = self.body(response)
        with self.get("/api/review") as response:
            self.assertIsNotNone(self.body(response)["rules"])
        # 文件再变：旧意见必须整体丢弃，不能拿旧结论套新改动。
        self.record_change(
            "b.txt",
            "--- a/b.txt\n+++ b/b.txt\n@@ -0,0 +1 @@\n+new\n",
            added=1,
            created=True,
        )
        with self.get("/api/review") as response:
            state = self.body(response)
        self.assertNotEqual(state["diffSha"], first["diffSha"])
        self.assertIsNone(state["rules"])
        self.assertIsNone(state["model"])

    def test_paths_filter_narrows_review(self) -> None:
        self.record_change("a.txt", CONFLICT_DIFF, added=4, removed=1)
        self.record_change(
            "b.txt",
            CONFLICT_DIFF.replace("a/a.txt", "a/b.txt").replace("b/a.txt", "b/b.txt"),
            added=4,
            removed=1,
        )
        with self.post("/api/review/rules", {"paths": ["a.txt"]}) as response:
            data = self.body(response)
        self.assertEqual(data["files"], 1)
        self.assertEqual(data["paths"], ["a.txt"])
        self.assertTrue(all(f["path"] == "a.txt" for f in data["findings"]))

    def test_path_escape_forbidden(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post("/api/review/rules", {"paths": ["../outside.txt"]})
        self.assertEqual(ctx.exception.code, 403)

    def test_invalid_source_bad_request(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post("/api/review/rules", {"source": "bogus"})
        self.assertEqual(ctx.exception.code, 400)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/api/review?source=bogus")
        self.assertEqual(ctx.exception.code, 400)

    def test_git_source_in_non_repo_bad_request(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post("/api/review/rules", {"source": "git"})
        self.assertEqual(ctx.exception.code, 400)

    def test_audit_records_counts_only(self) -> None:
        """审计复用 review.run：只有四个计数字段，意见正文一个字符都不进。"""
        self.record_change("a.txt", CONFLICT_DIFF, added=4, removed=1)
        with self.post("/api/review/rules", {"source": "session"}) as response:
            self.body(response)
        entries = self.audit_entries("review.run")
        self.assertEqual(len(entries), 1)
        envelope = {"ts", "seq", "session", "event", "pid", "prev", "hash"}
        payload = {k: v for k, v in entries[0].items() if k not in envelope}
        self.assertEqual(set(payload), {"files", "issues", "severity_high", "ms"})
        self.assertEqual(payload["files"], 1)
        self.assertGreaterEqual(payload["issues"], 1)
        self.assertGreaterEqual(payload["severity_high"], 1)
        raw = (self.ws / ".vibe" / "audit.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("<<<<<<<", raw)
        self.assertNotIn("残留合并冲突标记", raw)


class ModelFallbackTests(ReviewHttpBase):
    """模型输出不可用 / 意见无法定位时的兜底纪律。"""

    client_steps = ["这不是 JSON"]

    def test_invalid_model_output_needs_human(self) -> None:
        (self.ws / "a.txt").write_text("hello\n", encoding="utf-8", newline="")
        self.record_change("a.txt", CLEAN_DIFF, added=1, removed=1)
        with self.post("/api/review/model", {"source": "session"}) as response:
            data = self.body(response)
        model = data["model"]
        self.assertTrue(model["modelError"])
        self.assertTrue(model["needsHuman"])
        # 模型不可用时按规则归并：干净改动仍是 approve，但必须人工确认。
        self.assertEqual(model["verdict"], "approve")


class ModelDropTests(ReviewHttpBase):
    """模型意见定位到审查范围之外：丢弃并计数，不计入结论。"""

    client_steps = [
        json.dumps(
            {
                "verdict": "request_changes",
                "confidence": 0.9,
                "summary": "范围外意见",
                "findings": [
                    {
                        "severity": "major",
                        "category": "bug",
                        "path": "other.py",
                        "line": 1,
                        "title": "范围外的问题",
                    }
                ],
            },
            ensure_ascii=False,
        )
    ]

    def test_out_of_scope_finding_dropped(self) -> None:
        (self.ws / "a.txt").write_text("hello\n", encoding="utf-8", newline="")
        self.record_change("a.txt", CLEAN_DIFF, added=1, removed=1)
        with self.post("/api/review/model", {"source": "session"}) as response:
            data = self.body(response)
        model = data["model"]
        self.assertEqual(model["dropped"], 1)
        self.assertEqual(model["findings"], [])


class ReviewEdgeTests(ReviewHttpBase):
    """边界：空改动、并发审查、模型端点审计同样只记计数。"""

    def test_no_changes_approves_without_calling_model(self) -> None:
        with self.post("/api/review/model", {"source": "session"}) as response:
            data = self.body(response)
        model = data["model"]
        self.assertEqual(model["verdict"], "approve")
        self.assertEqual(model["findings"], [])
        self.assertEqual(model["reviewedPaths"], [])
        # 没有改动就不该白花一次模型调用。
        self.assertEqual(self.client.seen_messages, [])

    def test_state_with_no_changes_is_available(self) -> None:
        with self.get("/api/review") as response:
            data = self.body(response)
        self.assertTrue(data["available"])
        self.assertEqual(data["files"], 0)
        self.assertEqual(data["paths"], [])

    def test_second_review_rejected_while_one_running(self) -> None:
        """同一时刻只允许一场审查：锁被占住时第二个请求是 409，不是排队。"""
        session = self.host.session
        self.assertTrue(session._review_run_lock.acquire(blocking=False))
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.post("/api/review/rules", {"source": "session"})
            self.assertEqual(ctx.exception.code, 409)
        finally:
            session._review_run_lock.release()

    def test_model_audit_has_no_body_text(self) -> None:
        """模型端点同样只记四字段：结论摘要与意见正文都不进审计。"""
        (self.ws / "a.txt").write_text("hello\n", encoding="utf-8", newline="")
        self.record_change("a.txt", CLEAN_DIFF, added=1, removed=1)
        with self.post("/api/review/model", {"source": "session"}) as response:
            self.body(response)
        entries = self.audit_entries("review.run")
        self.assertEqual(len(entries), 1)
        raw = (self.ws / ".vibe" / "audit.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("未发现问题", raw)


@unittest.skipIf(GIT is None, "本机没有 git，跳过 Git 源用例")
class ReviewGitTests(ReviewHttpBase):
    """git 源：复用 gitinfo.diff（工作区相对 HEAD），不新增 diff 通道。"""

    def setUp(self) -> None:
        super().setUp()
        self._git("init", "-q")
        # 审计目录不进仓库，否则 review.run 落盘会污染后续 diff。
        (self.ws / ".gitignore").write_text(".vibe/\n", encoding="utf-8", newline="")
        (self.ws / "a.py").write_text("x = 1\n", encoding="utf-8", newline="")
        self._git("add", "-A")
        self._git(
            "-c", "user.email=dev@example.com", "-c", "user.name=Dev",
            "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init",
        )
        (self.ws / "a.py").write_text(
            "<<<<<<< HEAD\nx = 1\n=======\ny = 2\n>>>>>>> branch\n",
            encoding="utf-8",
            newline="",
        )

    def _git(self, *argv: str) -> str:
        proc = subprocess.run(  # noqa: S603
            ["git", *argv],
            cwd=str(self.ws),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            raise AssertionError(f"git {' '.join(argv)} 失败：{proc.stderr.strip()}")
        return proc.stdout

    def test_git_state_reports_changes(self) -> None:
        with self.get("/api/review?source=git") as response:
            data = self.body(response)
        self.assertTrue(data["available"])
        self.assertEqual(data["source"], "git")
        self.assertIn("a.py", data["paths"])
        self.assertIsNone(data["rules"])

    def test_git_rules_find_conflict(self) -> None:
        with self.post("/api/review/rules", {"source": "git"}) as response:
            data = self.body(response)
        rules = [f for f in data["findings"] if f["rule"] == "conflict-marker"]
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["path"], "a.py")
        self.assertEqual(rules[0]["severity"], "critical")

    def test_git_model_rules_force_block(self) -> None:
        with self.post("/api/review/model", {"source": "git"}) as response:
            data = self.body(response)
        self.assertEqual(data["model"]["verdict"], "block")
        self.assertIn("a.py", data["model"]["reviewedPaths"])


if __name__ == "__main__":
    unittest.main()