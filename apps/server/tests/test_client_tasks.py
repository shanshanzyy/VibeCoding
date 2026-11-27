"""治理面任务下发（D1）的接口测试。

覆盖六类风险：

1. **越权**：只能给本人名下的设备下发/回报；匿名 401、viewer 只读。
2. **重复领取**：同设备两个轮询线程并发 claim，只能有一个拿到。
3. **状态机**：pending 不能直接 succeeded；取消后不能再回报。
4. **正文边界**：摘要硬截断 500；审计 detail **不含 prompt / summary**。
5. **过期**：超过 TTL 的 pending 领取不到，列表显示 expired。
6. **正常链路**：创建 → 领取 → 回报 → 列表状态推进。
"""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from tests.support import (
    TempDirTestCase,
    bootstrap_and_login,
    frozen,
    http_get,
    serve_app,
)

from vibe_server import rbac
from vibe_server.api.routes import API

PROMPT = "TOP-SECRET-PROMPT: summarize the open issues"
SUMMARY_MARKER = "TOP-SECRET-SUMMARY"


def http_post(base: str, path: str, payload: dict, *, token: str = "") -> tuple[int, Any]:
    """POST JSON；204 也当正常结果返回（没任务正是轮询的常态）。"""
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(base + path, data=data, method="POST")
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(request, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, raw


class ClientTasksApiTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.clock = frozen(1_700_000_000)
        self.app = self.make_app(clock=self.clock)
        self.base = serve_app(self, self.app)
        self.session = bootstrap_and_login(self.app)
        self.owner_token = self.session["accessToken"]
        self.owner_device = self.session["deviceId"]
        self.owner_id = self.session["user"]["id"]
        self.owner = self.app.auth_service.authenticate(self.owner_token)

    # ---------------------------------------------------------------- 夹具
    def _register(self, role: str, email: str, fingerprint: str) -> dict[str, Any]:
        team_id = str(self.app.store.find_team_by_slug("default")["id"])
        enrollment = self.app.auth_service.create_enrollment(
            actor=self.owner, team_id=team_id, role=role
        )
        return self.app.auth_service.register_with_enrollment(
            enrollment_token=enrollment["enrollmentToken"],
            email=email,
            password="Str0ng!Passw0rd",
            device_name="dev-device",
            platform="test",
            fingerprint=fingerprint,
        )

    def _create(
        self,
        *,
        token: str | None = None,
        device_id: str = "",
        prompt: str = PROMPT,
        ttl: int = 0,
    ) -> tuple[int, Any]:
        return http_post(
            self.base,
            API + "/client/tasks",
            {
                "deviceId": device_id or self.owner_device,
                "prompt": prompt,
                "ttlSeconds": ttl,
            },
            token=self.owner_token if token is None else token,
        )

    def _claim(
        self, *, token: str | None = None, device_id: str = ""
    ) -> tuple[int, Any]:
        return http_post(
            self.base,
            API + "/client/tasks/claim",
            {"deviceId": device_id or self.owner_device},
            token=self.owner_token if token is None else token,
        )

    def _report(
        self,
        task_id: str,
        state: str,
        *,
        summary: str = "",
        error: str = "",
        token: str | None = None,
    ) -> tuple[int, Any]:
        return http_post(
            self.base,
            API + f"/client/tasks/{task_id}/result",
            {"state": state, "summary": summary, "error": error},
            token=self.owner_token if token is None else token,
        )

    def _list(self, *, token: str | None = None, query: str = "") -> tuple[int, Any]:
        path = API + "/client/tasks" + (("?" + query) if query else "")
        status, body, _headers = http_get(
            self.base, path, token=self.owner_token if token is None else token
        )
        return status, json.loads(body) if body else None

    def _audit_details(self) -> str:
        rows = self.app.store.list_auth_events(limit=200, user_id=self.owner_id)
        return "\n".join(str(row.get("detail") or "") for row in rows)

    # ------------------------------------------------------------ 正常链路
    def test_create_claim_report_success(self) -> None:
        status, created = self._create()
        self.assertEqual(status, 201, created)
        self.assertEqual(created["state"], "pending")
        self.assertEqual(created["prompt"], PROMPT)
        task_id = created["taskId"]

        status, claimed = self._claim()
        self.assertEqual(status, 200, claimed)
        self.assertEqual(claimed["taskId"], task_id)
        self.assertEqual(claimed["state"], "claimed")
        self.assertEqual(claimed["prompt"], PROMPT)

        status, reported = self._report(task_id, "succeeded", summary="done")
        self.assertEqual(status, 200, reported)
        self.assertEqual(reported["state"], "succeeded")
        self.assertEqual(reported["summary"], "done")
        self.assertIsNotNone(reported["finishedAt"])

        status, listed = self._list()
        self.assertEqual(status, 200, listed)
        self.assertEqual(len(listed["tasks"]), 1)
        self.assertEqual(listed["tasks"][0]["state"], "succeeded")
        # 列表不是取正文的入口。
        self.assertNotIn("prompt", listed["tasks"][0])

    def test_list_can_filter_by_state_and_device(self) -> None:
        self._create()
        self._create(prompt="second")

        status, listed = self._list(query="state=pending&deviceId=" + self.owner_device)
        self.assertEqual(status, 200, listed)
        self.assertEqual(len(listed["tasks"]), 2)

        status, listed = self._list(query="state=succeeded")
        self.assertEqual(status, 200, listed)
        self.assertEqual(listed["tasks"], [])

    # ---------------------------------------------------------------- 越权
    def test_anonymous_is_rejected(self) -> None:
        status, body = self._create(token="")
        self.assertEqual(status, 401, body)
        status, body = self._claim(token="")
        self.assertEqual(status, 401, body)

    def test_cannot_dispatch_to_another_users_device(self) -> None:
        dev = self._register(rbac.ROLE_DEVELOPER, "dev@corp.example", "fp-dev-1")
        status, body = self._create(device_id=dev["deviceId"])
        self.assertEqual(status, 403, body)

    def test_viewer_cannot_create(self) -> None:
        viewer = self._register(rbac.ROLE_VIEWER, "viewer@corp.example", "fp-viewer")
        status, body = self._create(
            token=viewer["accessToken"], device_id=viewer["deviceId"]
        )
        self.assertEqual(status, 403, body)

    def test_developer_can_dispatch_to_own_device(self) -> None:
        dev = self._register(rbac.ROLE_DEVELOPER, "dev2@corp.example", "fp-dev-2")
        status, body = self._create(
            token=dev["accessToken"], device_id=dev["deviceId"]
        )
        self.assertEqual(status, 201, body)

    # ------------------------------------------------------------ 并发领取
    def test_concurrent_claims_only_one_wins(self) -> None:
        status, created = self._create()
        self.assertEqual(status, 201, created)

        barrier = threading.Barrier(2)
        results: list[int] = []
        lock = threading.Lock()

        def worker() -> None:
            barrier.wait(timeout=5)
            code, _body = self._claim()
            with lock:
                results.append(code)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(sorted(results), [200, 204], results)

    # ------------------------------------------------------------ 状态机
    def test_pending_cannot_jump_to_succeeded(self) -> None:
        _status, created = self._create()
        status, body = self._report(created["taskId"], "succeeded")
        self.assertEqual(status, 409, body)

    def test_cancelled_task_cannot_be_reported(self) -> None:
        _status, created = self._create()
        task_id = created["taskId"]
        status, body = http_post(
            self.base, API + f"/client/tasks/{task_id}/cancel", {}, token=self.owner_token
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "cancelled")

        status, body = self._claim()
        self.assertEqual(status, 204, body)

        status, body = self._report(task_id, "succeeded")
        self.assertEqual(status, 409, body)

    def test_running_then_succeeded(self) -> None:
        _status, created = self._create()
        self._claim()
        status, running = self._report(created["taskId"], "running")
        self.assertEqual(status, 200, running)
        self.assertEqual(running["state"], "running")
        self.assertIsNone(running["finishedAt"])

        status, done = self._report(created["taskId"], "succeeded", summary="ok")
        self.assertEqual(status, 200, done)
        self.assertEqual(done["state"], "succeeded")

    # ------------------------------------------------------------ 正文边界
    def test_summary_is_truncated_to_500(self) -> None:
        _status, created = self._create()
        self._claim()
        long_summary = SUMMARY_MARKER + "x" * 2000
        status, reported = self._report(
            created["taskId"], "succeeded", summary=long_summary
        )
        self.assertEqual(status, 200, reported)
        self.assertEqual(len(reported["summary"]), 500)
        self.assertTrue(reported["summary"].startswith(SUMMARY_MARKER))

    def test_audit_never_contains_prompt_or_summary(self) -> None:
        _status, created = self._create()
        self._claim()
        self._report(created["taskId"], "succeeded", summary=SUMMARY_MARKER)

        details = self._audit_details()
        self.assertIn(created["taskId"], details)  # 审计确实记了这条任务
        self.assertNotIn("TOP-SECRET-PROMPT", details)
        self.assertNotIn(SUMMARY_MARKER, details)

    def test_prompt_too_long_is_rejected(self) -> None:
        status, body = self._create(prompt="x" * 8001)
        self.assertEqual(status, 400, body)

    def test_invalid_ttl_is_rejected(self) -> None:
        for ttl in (1, 86401):
            with self.subTest(ttl=ttl):
                status, body = self._create(ttl=ttl)
                self.assertEqual(status, 400, body)

    # ---------------------------------------------------------------- 过期
    def test_task_expires_after_ttl(self) -> None:
        _status, created = self._create(ttl=60)
        self.clock.advance(61)

        status, body = self._claim()
        self.assertEqual(status, 204, body)

        status, listed = self._list(query="deviceId=" + self.owner_device)
        self.assertEqual(status, 200, listed)
        self.assertEqual(listed["tasks"][0]["state"], "expired")
        self.assertEqual(listed["tasks"][0]["taskId"], created["taskId"])

    def test_claim_sets_queue_wait_ms_in_audit(self) -> None:
        self._create()
        self.clock.advance(7)
        status, claimed = self._claim()
        self.assertEqual(status, 200, claimed)

        rows = self.app.store.list_auth_events(limit=50, user_id=self.owner_id)
        claimed_rows = [r for r in rows if r["kind"] == "audit.client_task_claimed"]
        self.assertTrue(claimed_rows)
        self.assertIn("ms=7", str(claimed_rows[0]["detail"]))


if __name__ == "__main__":
    unittest.main()
