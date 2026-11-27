"""治理面任务下发轮询器（D2）。

三条硬边界，任何一条被破坏都要当 bug 修：

1. **只投只读池** —— 唯一执行入口是 `pool.submit(prompt)`，池内部用
   `build_readonly_registry()` 且审批回调恒 deny（见 `async_agent/pool.py`）。
   这里不新增 shell / 写盘通道。
2. **只回状态 + 截断摘要** —— 回报体只有 `state/summary/error`，摘要 ≤500、
   错误 ≤1000；任务正文与完整结论都不出机（ADR-006）。
3. **治理面是增强** —— 治理面不可达、401 刷新失败、409 冲突都只记一条日志，
   轮询线程继续活着；本地能力不受任何影响。

单步逻辑放在 `tick_once()`，测试可以不打线程直接驱动。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

log = logging.getLogger(__name__)

SUMMARY_MAX_CHARS = 500
ERROR_MAX_CHARS = 1000
#: 轮询后台任务状态的间隔（秒）。
POLL_SECONDS = 0.5
#: 等待后台任务完成的上限（秒）。池本身也有超时，这里只是兜底。
MAX_WAIT_SECONDS = 900

_TERMINAL = frozenset({"succeeded", "failed", "cancelled"})


class TaskDispatcher:
    """领取治理面任务并投只读后台任务池。

    `client` 需要 `ensure_token()` 与 `request(method, path, *, body, token)`
    （`GovernanceClient` 的形状）；`pool` 需要 `submit(prompt) -> task_id`
    与 `status(task_id) -> dict | None`（`AgentTaskPool` 的形状）。
    """

    def __init__(
        self,
        *,
        client: Any,
        pool: Any,
        device_id: str = "",
        interval: int = 5,
        now: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        poll_seconds: float = POLL_SECONDS,
        max_wait: float = MAX_WAIT_SECONDS,
    ) -> None:
        self._client = client
        self._pool = pool
        self._device_id = device_id
        self._interval = max(1, int(interval))
        self._now = now
        self._sleep = sleep
        self._poll_seconds = max(0.0, float(poll_seconds))
        self._max_wait = max(1.0, float(max_wait))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---------------------------------------------------------------- 生命周期
    def start(self) -> None:
        """起常驻线程。重复调用幂等。"""
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="vibe-task-dispatch", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """协作式停止并等待线程退出。幂等。"""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=self._interval + 1.0)
        self._thread = None

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self.tick_once()
            except Exception:  # noqa: BLE001 - 后台线程不能因一次抖动而死
                log.debug("任务下发轮询失败", exc_info=True)

    # ---------------------------------------------------------------- 单步
    def tick_once(self) -> str | None:
        """领一条任务并执行完。返回领取到的 taskId；没有任务返回 None。"""
        device_id = self._device_id or self._guess_device_id()
        if not device_id:
            return None

        token = self._client.ensure_token()
        response = self._client.request(
            "POST",
            "/client/tasks/claim",
            body={"deviceId": device_id},
            token=token,
        )
        if int(getattr(response, "status", 0) or 0) != 200:
            return None
        task = getattr(response, "body", None) or {}
        task_id = str(task.get("taskId") or "")
        prompt = str(task.get("prompt") or "")
        if not task_id or not prompt:
            return None

        try:
            pool_task_id = str(self._pool.submit(prompt))
        except Exception as exc:  # noqa: BLE001 - 池拒绝要如实回报，不能吞
            self._report(task_id, "failed", error=f"后台任务池拒绝：{exc}", token=token)
            return task_id

        result = self._wait_for(pool_task_id)
        state = "succeeded" if result.get("state") == "succeeded" else "failed"
        self._report(
            task_id,
            state,
            summary=str(result.get("summary") or ""),
            error=str(result.get("error") or ""),
            token=token,
        )
        return task_id

    # ---------------------------------------------------------------- 内部
    def _guess_device_id(self) -> str:
        credentials = getattr(self._client, "credentials", None)
        return str(getattr(credentials, "device_id", "") or "")

    def _wait_for(self, pool_task_id: str) -> dict[str, Any]:
        deadline = self._now() + self._max_wait
        while self._now() < deadline and not self._stop.is_set():
            status = self._pool.status(pool_task_id)
            if status and status.get("state") in _TERMINAL:
                return status
            self._sleep(self._poll_seconds)
        return {"state": "failed", "error": "等待后台任务完成超时"}

    def _report(
        self,
        task_id: str,
        state: str,
        *,
        summary: str = "",
        error: str = "",
        token: str = "",
    ) -> None:
        """回报结果。失败只记日志 —— 任务已经执行完，回报失败不该拖垮轮询。"""
        try:
            self._client.request(
                "POST",
                f"/client/tasks/{task_id}/result",
                body={
                    "state": state,
                    "summary": str(summary or "")[:SUMMARY_MAX_CHARS],
                    "error": str(error or "")[:ERROR_MAX_CHARS],
                },
                token=token or self._client.ensure_token(),
            )
        except Exception:  # noqa: BLE001
            log.debug("任务结果回报失败 task=%s", task_id, exc_info=True)


__all__ = [
    "ERROR_MAX_CHARS",
    "MAX_WAIT_SECONDS",
    "POLL_SECONDS",
    "SUMMARY_MAX_CHARS",
    "TaskDispatcher",
]
