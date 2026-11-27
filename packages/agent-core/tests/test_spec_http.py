"""Spec 驱动开发（M35-D）的 host 侧用例：门控、端点、计划卡载荷。

三条契约：

1. **默认关 = 与未实现前一致**：两个端点一律 400，`describe()` 的
   `specEnabled` 为 False，`run.plan` payload 里没有 `spec` 键；
2. **开启后是用户本人动作**：状态查询与验证报告生成可用，报告落盘；
3. **计划卡载荷兼容**：只有已确认 spec 存在时才追加 `spec`，旧客户端不受影响。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.config import Config  # noqa: E402
from agent_core.host import protocol as P  # noqa: E402
from agent_core.host.server import HostServer  # noqa: E402
from tests.test_agent_loop import FakeClient  # noqa: E402
from tests.test_spec import SPEC_BODY, _acceptance  # noqa: E402


class _SpecHostFixture(unittest.TestCase):
    enabled = False

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        config = replace(Config.load(self.ws), spec_enabled=self.enabled)
        self.host = HostServer(
            config, port=0,
            client=FakeClient([[("update_plan", {"steps": [{"text": "改代码"}]})], "好。"]),
        )
        self.host.start_background()
        self.base = f"http://127.0.0.1:{self.host.port}"
        self.token = self.host.guard.token
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        self.host.shutdown()
        self._tmp.cleanup()

    def _request(self, path: str, *, method: str = "GET", body: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("X-Vibe-Token", self.token)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        return self._opener.open(request, timeout=10)

    def _error(self, path: str, *, method: str = "GET", body: dict | None = None) -> dict:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request(path, method=method, body=body)
        return json.loads(ctx.exception.read().decode("utf-8"))

    def _write_spec(self) -> None:
        self.host.ctx.session.spec_service().write(
            slug="demo", title="T", markdown=SPEC_BODY, acceptance=_acceptance()
        )


class SpecHostClosedTests(_SpecHostFixture):
    enabled = False

    def test_endpoints_are_400_when_disabled(self) -> None:
        payload = self._error("/api/spec")
        self.assertIn("未启用", payload["error"])
        payload = self._error("/api/spec/verify", method="POST", body={})
        self.assertIn("未启用", payload["error"])

    def test_describe_reports_disabled(self) -> None:
        with self._request("/api/state") as response:
            data = json.loads(response.read().decode("utf-8"))
        self.assertFalse(data["config"]["specEnabled"])

    def test_plan_payload_has_no_spec_key(self) -> None:
        session = self.host.ctx.session
        self.assertEqual(session.agent.run("改代码"), "好。")
        plans = [e for e in session.bus.snapshot(400) if e["type"] == P.RUN_PLAN]
        self.assertTrue(plans)
        self.assertTrue(all("spec" not in event for event in plans))
        self.assertFalse((self.ws / "docs").exists())
        self.assertFalse((self.ws / ".vibe" / "specs.json").exists())


class SpecHostEnabledTests(_SpecHostFixture):
    enabled = True

    def test_status_and_verify_endpoints(self) -> None:
        (self.ws / "app.py").write_text("print('hello')\n", encoding="utf-8")
        self._write_spec()

        with self._request("/api/spec") as response:
            data = json.loads(response.read().decode("utf-8"))
        self.assertTrue(data["enabled"])
        self.assertEqual(data["active"], "demo")
        self.assertEqual(data["specs"][0]["slug"], "demo")

        with self._request("/api/spec/verify", method="POST", body={}) as response:
            result = json.loads(response.read().decode("utf-8"))
        self.assertEqual(result["counts"], {"passed": 1, "failed": 1, "skipped": 1})
        self.assertTrue((self.ws / result["reportPath"]).is_file())

    def test_verify_unknown_spec_is_400(self) -> None:
        payload = self._error("/api/spec/verify", method="POST", body={"slug": "nope"})
        self.assertIn("spec", payload["error"])

    def test_plan_payload_carries_spec_summary(self) -> None:
        self._write_spec()
        session = self.host.ctx.session
        self.assertEqual(session.agent.run("改代码"), "好。")
        plans = [e for e in session.bus.snapshot(400) if e["type"] == P.RUN_PLAN]
        self.assertTrue(plans)
        spec = plans[-1].get("spec")
        self.assertIsNotNone(spec, "开启且已落盘时应带 spec 摘要")
        self.assertEqual(spec["slug"], "demo")
        self.assertEqual([a["id"] for a in spec["acceptance"]], ["A1", "A2", "A3"])
        self.assertTrue(all(a["result"] == "skipped" for a in spec["acceptance"]))

        # 刷新页面走 describe() 的权威快照，spec 也必须一起补回来。
        with self._request("/api/state") as response:
            state = json.loads(response.read().decode("utf-8"))
        self.assertEqual(state["plan"]["spec"]["slug"], "demo")


if __name__ == "__main__":
    unittest.main()
