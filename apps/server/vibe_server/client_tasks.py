"""治理面任务下发（D1）。

治理面只做三件事：**登记任务、原子派发、收回报**。任务正文（`prompt`）
只在这条链路上出现；审计只记 id / deviceId / 状态这类元数据，
结果摘要进表前硬截断到 500 字 —— 与 ADR-006 的「不落正文」同口径。

状态机是硬约束，任何非法流转都返回 409 而不是静默改写：

    pending ──claim──> claimed ──running──> running
       │                  │                   │
       │                  └──── succeeded/failed
       └──cancel──> cancelled

`pending/claimed/running` 超过 `created_at + ttl_seconds` 视为 `expired`，
由 `expire_tasks` 在每次读写前顺手推进；这条不做定时器，避免多实例各跑一份。
"""

from __future__ import annotations

from typing import Any

from .errors import BadRequest, Conflict, Forbidden, NotFound
from .ids import new_id

#: 任务正文上限。与后台任务池的单任务约束同量级，防止把一条任务当文件传。
PROMPT_MAX_CHARS = 8000
#: 回报摘要上限。超出直接截断而不是拒收 —— 状态比摘要更重要。
SUMMARY_MAX_CHARS = 500
#: 错误摘要上限。
ERROR_MAX_CHARS = 1000

TTL_MIN_SECONDS = 60
TTL_MAX_SECONDS = 86400
TTL_DEFAULT_SECONDS = 3600

STATES = ("pending", "claimed", "running", "succeeded", "failed", "cancelled", "expired")
_TERMINAL = frozenset({"succeeded", "failed", "cancelled", "expired"})
_REPORTABLE = ("running", "succeeded", "failed")


def _optional_int(value: Any) -> int | None:
    return int(value) if value is not None else None


def public_view(row: dict[str, Any], *, include_prompt: bool = False) -> dict[str, Any]:
    """接口视图。默认**不带正文**，只有创建/领取两处显式打开。"""
    view: dict[str, Any] = {
        "taskId": str(row.get("id") or ""),
        "deviceId": str(row.get("device_id") or ""),
        "state": str(row.get("state") or ""),
        "createdAt": int(row.get("created_at") or 0),
        "claimedAt": _optional_int(row.get("claimed_at")),
        "finishedAt": _optional_int(row.get("finished_at")),
        "summary": str(row.get("summary") or ""),
        "error": str(row.get("error") or ""),
        "ttlSeconds": int(row.get("ttl_seconds") or TTL_DEFAULT_SECONDS),
    }
    if include_prompt:
        view["prompt"] = str(row.get("prompt") or "")
    return view


class ClientTaskService:
    """任务下发业务层。所有写入口都在这里做归属与状态校验。"""

    def __init__(self, *, store: Any, clock: Any) -> None:
        self.store = store
        self.clock = clock

    def _now(self) -> int:
        return int(self.clock.now())

    # ------------------------------------------------------------------ 归属
    def _require_device(self, actor: Any, device_id: str) -> dict[str, Any]:
        """设备必须存在、未撤销、且属于当前用户。

        归属只认 `devices.user_id`，不看 team：任务正文是用户自己的 Prompt，
        团队管理员也不该借「管人」顺手读别人的正文与结果。
        """
        device = self.store.get_device(device_id)
        if device is None or device.get("revoked_at"):
            raise NotFound("设备不存在或已撤销")
        if str(device.get("user_id") or "") != str(getattr(actor, "user_id", "") or ""):
            raise Forbidden("只能给本人名下的设备下发或回报任务")
        return device

    # ------------------------------------------------------------------ 创建
    def create(
        self,
        *,
        actor: Any,
        device_id: str,
        prompt: str,
        ttl_seconds: int = 0,
    ) -> dict[str, Any]:
        did = str(device_id or "").strip()
        if not did:
            raise BadRequest("缺少 deviceId")
        text = str(prompt or "")
        if not text.strip():
            raise BadRequest("prompt 不能为空")
        if len(text) > PROMPT_MAX_CHARS:
            raise BadRequest(f"prompt 不能超过 {PROMPT_MAX_CHARS} 字")
        ttl = int(ttl_seconds or TTL_DEFAULT_SECONDS)
        if not TTL_MIN_SECONDS <= ttl <= TTL_MAX_SECONDS:
            raise BadRequest(
                f"ttlSeconds 必须在 {TTL_MIN_SECONDS}..{TTL_MAX_SECONDS} 之间"
            )
        self._require_device(actor, did)
        row = self.store.insert_task(
            new_id("task"),
            device_id=did,
            created_by=str(getattr(actor, "user_id", "") or ""),
            prompt=text,
            ttl_seconds=ttl,
            now=self._now(),
        )
        return public_view(row, include_prompt=True)

    # ------------------------------------------------------------------ 查询
    def list(
        self,
        *,
        actor: Any,
        device_id: str = "",
        state: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if state and state not in STATES:
            raise BadRequest(f"state 取值非法，可选: {'/'.join(STATES)}")
        did = str(device_id or "").strip()
        if did:
            self._require_device(actor, did)
        self.store.expire_tasks(self._now())
        # 非组织级只能看自己创建的任务；组织级（owner/auditor）可看全量，
        # 但视图仍不带 prompt —— 列表不是取正文的入口。
        creator = "" if getattr(actor, "is_org_wide", False) else str(actor.user_id)
        rows = self.store.list_tasks(
            device_id=did,
            created_by=creator,
            state=state,
            limit=max(1, min(int(limit), 500)),
        )
        return [public_view(row) for row in rows]

    def get(self, *, actor: Any, task_id: str) -> dict[str, Any]:
        row = self.store.get_task(task_id)
        if row is None:
            raise NotFound("任务不存在")
        self._require_device(actor, str(row.get("device_id") or ""))
        return public_view(row)

    # ------------------------------------------------------------------ 领取
    def claim(self, *, actor: Any, device_id: str = "") -> dict[str, Any] | None:
        did = str(device_id or "").strip() or str(getattr(actor, "device_id", "") or "")
        if not did:
            raise BadRequest("缺少 deviceId")
        self._require_device(actor, did)
        now = self._now()
        self.store.expire_tasks(now)
        row = self.store.claim_task(did, now)
        return public_view(row, include_prompt=True) if row else None

    # ------------------------------------------------------------------ 回报
    def report(
        self,
        *,
        actor: Any,
        task_id: str,
        state: str,
        summary: str = "",
        error: str = "",
    ) -> dict[str, Any]:
        row = self.store.get_task(task_id)
        if row is None:
            raise NotFound("任务不存在")
        self._require_device(actor, str(row.get("device_id") or ""))
        if state not in _REPORTABLE:
            raise BadRequest("state 只能是 running / succeeded / failed")
        summary_text = str(summary or "")[:SUMMARY_MAX_CHARS]
        error_text = str(error or "")[:ERROR_MAX_CHARS]
        now = self._now()
        self.store.expire_tasks(now)
        if not self.store.finish_task(
            task_id, state=state, summary=summary_text, error=error_text, now=now
        ):
            current = self.store.get_task(task_id) or row
            raise Conflict(
                f"任务当前状态是 {current.get('state')}，不允许流转到 {state}"
            )
        return public_view(self.store.get_task(task_id) or row)

    # ------------------------------------------------------------------ 取消
    def cancel(self, *, actor: Any, task_id: str) -> dict[str, Any]:
        row = self.store.get_task(task_id)
        if row is None:
            raise NotFound("任务不存在")
        if not getattr(actor, "is_org_wide", False) and str(
            row.get("created_by") or ""
        ) != str(getattr(actor, "user_id", "") or ""):
            raise Forbidden("只能取消本人创建的任务")
        now = self._now()
        self.store.expire_tasks(now)
        if not self.store.cancel_task(task_id, now):
            current = self.store.get_task(task_id) or row
            raise Conflict(f"任务当前状态是 {current.get('state')}，无法取消")
        result = public_view(self.store.get_task(task_id) or row)
        if result["state"] in _TERMINAL and result["state"] != "cancelled":
            # `expire_tasks` 抢先把它推进终态：语义上确实没取消成功。
            raise Conflict(f"任务已 {result['state']}，无法取消")
        return result


__all__ = [
    "ClientTaskService",
    "ERROR_MAX_CHARS",
    "PROMPT_MAX_CHARS",
    "STATES",
    "SUMMARY_MAX_CHARS",
    "TTL_DEFAULT_SECONDS",
    "TTL_MAX_SECONDS",
    "TTL_MIN_SECONDS",
    "public_view",
]
