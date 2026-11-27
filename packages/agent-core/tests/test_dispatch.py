"""治理面任务下发轮询器（D2）测试。

用鸭子类型的假客户端 / 假任务池驱动 `tick_once()`，不联网、不起线程：

1. 开关默认关（Config 默认值）。
2. 正常链路：claim → submit → 成功回报。
3. 池失败 / 拒绝 / 摘要超长 → 回报 failed 且截断。
4. 没有任务（204）→ 不提交。
"""

from __future__ import annotations

import tempfile
import unittest
from types import SimpleNamespace
from typing import Any

from agent_core.config import Config
from agent_core.dispatch import TaskDispatcher
from agent_core.dispatch.poller import ERROR_MAX_CHARS, SUMMARY_MAX_CHARS


class _Response:
    def __init__(self, status: int, body: dict[str, Any] | None = None) -> None:
        self.status = status
        self.body = body or {}


class _FakeClient:
    def __init__(self, claim: _Response) -> None:
        self.credentials = SimpleNamespace(device_id="dev-1")
        self.claim = claim
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def ensure_token(self) -> str:
        return "token-1"

    def request(self, method: str, path: str, *, body=None, token="") -> _Response:
        self.calls.append((method, path, dict(body or {})))
        if path.endswith("/client/tasks/claim"):
            return self.claim
        return _Response(200, {"ok": True})

    def results(self) -> list[dict[str, Any]]:
        return [
            body
            for _method, path, body in self.calls
            if path.endswith("/result")
        ]


class _FakePool:
    def __init__(self, status: dict[str, Any] | None = None, *, raises: Exception | None = None) -> None:
        self.status_value = status or {"state": "succeeded", "summary": "ok", "error": ""}
        self.raises = raises
        self.submitted: list[str] = []

    def submit(self, prompt: str) -> str:
        if self.raises is not None:
            raise self.raises
        self.submitted.append(prompt)
        return "pool-1"

    def status(self, task_id: str) -> dict[str, Any] | None:
        return self.status_value


class _StepClock:
    """每次调用前进固定秒数，用来稳定命中超时/正常路径。"""

    def __init__(self, step: float) -> None:
        self.step = step
        self.value = 0.0

    def __call__(self) -> float:
        self.value += self.step
        return self.value


def _dispatcher(
    client: _FakeClient, pool: _FakePool, *, clock: Any = None, max_wait: float = 900
) -> TaskDispatcher:
    return TaskDispatcher(
        client=client,
        pool=pool,
        interval=1,
        now=clock or (lambda: 0.0),
        sleep=lambda _seconds: None,
        poll_seconds=0,
        max_wait=max_wait,
    )


class ConfigTests(unittest.TestCase):
    def test_default_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Config.load(tmp)
        self.assertFalse(config.task_dispatch_enabled)
        self.assertEqual(config.task_dispatch_interval, 5)

    def test_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Config.load(tmp, task_dispatch_enabled=True, task_dispatch_interval=9)
        self.assertTrue(config.task_dispatch_enabled)
        self.assertEqual(config.task_dispatch_interval, 9)


class DispatchTests(unittest.TestCase):
    def test_claim_and_report_success(self) -> None:
        client = _FakeClient(
            _Response(200, {"taskId": "t1", "prompt": "summarize", "state": "claimed"})
        )
        pool = _FakePool({"state": "succeeded", "summary": "done", "error": ""})

        task_id = _dispatcher(client, pool).tick_once()

        self.assertEqual(task_id, "t1")
        self.assertEqual(pool.submitted, ["summarize"])
        results = client.results()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["state"], "succeeded")
        self.assertEqual(results[0]["summary"], "done")

    def test_no_task_does_not_submit(self) -> None:
        client = _FakeClient(_Response(204))
        pool = _FakePool()

        self.assertIsNone(_dispatcher(client, pool).tick_once())
        self.assertEqual(pool.submitted, [])

    def test_pool_failure_reports_failed_with_truncated_error(self) -> None:
        client = _FakeClient(_Response(200, {"taskId": "t2", "prompt": "p"}))
        pool = _FakePool(
            {"state": "failed", "summary": "", "error": "x" * 5000}
        )

        _dispatcher(client, pool).tick_once()

        result = client.results()[0]
        self.assertEqual(result["state"], "failed")
        self.assertEqual(len(result["error"]), ERROR_MAX_CHARS)

    def test_summary_is_truncated(self) -> None:
        client = _FakeClient(_Response(200, {"taskId": "t3", "prompt": "p"}))
        pool = _FakePool({"state": "succeeded", "summary": "y" * 2000, "error": ""})

        _dispatcher(client, pool).tick_once()

        self.assertEqual(len(client.results()[0]["summary"]), SUMMARY_MAX_CHARS)

    def test_submit_rejection_is_reported(self) -> None:
        client = _FakeClient(_Response(200, {"taskId": "t4", "prompt": "p"}))
        pool = _FakePool(raises=ValueError("后台任务描述过长"))

        _dispatcher(client, pool).tick_once()

        result = client.results()[0]
        self.assertEqual(result["state"], "failed")
        self.assertIn("后台任务池拒绝", result["error"])

    def test_wait_timeout_reports_failed(self) -> None:
        client = _FakeClient(_Response(200, {"taskId": "t5", "prompt": "p"}))
        pool = _FakePool({"state": "running", "summary": "", "error": ""})

        task_id = _dispatcher(client, pool, clock=_StepClock(10), max_wait=5).tick_once()

        self.assertEqual(task_id, "t5")
        result = client.results()[0]
        self.assertEqual(result["state"], "failed")
        self.assertIn("超时", result["error"])

    def test_claim_unauthorized_does_not_raise(self) -> None:
        """治理面不可达 / 凭证失效时 tick 不该炸，交给外层线程兜底。"""
        client = _FakeClient(_Response(401))
        pool = _FakePool()

        self.assertIsNone(_dispatcher(client, pool).tick_once())
        self.assertEqual(pool.submitted, [])


if __name__ == "__main__":
    unittest.main()
