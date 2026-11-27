"""调试会话编排（M17 / C1–C3）—— 一个会话、一台适配器、两棵进程树。

## 状态机

```
idle → launching → running ⇄ stopped → exited → terminated
          └────────── error ──────────┘
```

- **单活动会话**：已有会话时 `start` 明确报错，不静默替换（否则用户会以为
  断点还在，其实早换了进程）。
- **空闲不常驻**：会话结束即回收；调试**不缓存**（与 LSP 的按需缓存放手不同，
  因为一次只有一个会话）。
- **停下 = 收两棵树**：适配器会拉起被调试程序，`stop()` 用
  `terminal/manager.kill_tree` 收整棵进程树，口径与终端完全一致。

## 落盘（C3）

`<workspace>/.vibe/debug.json` 是**宿主资产**（同 `.vibe/checkpoints/`）：
宿主按绝对路径原子写，**不走模型写盘通道**，模型仍不可写 `.vibe/`。
`env` **只落键名** —— 值往往是密钥，启动时从进程环境取。

## 审计（ADR-006）

只记 `debug.session` 的 `session_id / adapter / action / reason / ms`。
**变量值、源码正文、调试输出正文**一个字符都不出机；输出正文只经
`debug.output` 事件回本机界面。
"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .adapters import detect_all, language_for, probe_adapter
from .client import DapClient, DebugError
from .model import (
    Breakpoint,
    DebugSessionSpec,
    Scope,
    StackFrame,
    Variable,
    WatchExpression,
)
from ..terminal.manager import kill_tree

# 变量单次懒取上限：DAP `variables` 一次要多了会把界面与内存一起拉爆。
MAX_VARIABLES_PER_CALL = 200
# 调用栈一次取的深度上限（C2）。
MAX_STACK_FRAMES = 20
# launch 配置条数上限（防止一个 JSON 把面板撑成书）。
MAX_LAUNCH_CONFIGS = 20
# 断点条件表达式长度上限。
MAX_CONDITION_CHARS = 500
# 命中次数表达式长度上限（M18：如 `>5`、`%3`，由适配器解释）。
MAX_HIT_CONDITION_CHARS = 100
# 日志断点模板长度上限（M18）。
MAX_LOG_MESSAGE_CHARS = 500
# 单条监视表达式长度上限（M18）。
MAX_WATCH_CHARS = 500

_STOP_REASON_MAP = {
    "entry": "entry",
    "initial": "entry",
    "breakpoint": "breakpoint",
    "function breakpoint": "breakpoint",
    "data breakpoint": "breakpoint",
    "instruction breakpoint": "breakpoint",
    "step": "step",
    "exception": "exception",
    "pause": "pause",
}


class DebugManager:
    """一条调试会话的完整编排。所有公开方法线程安全。"""

    def __init__(
        self,
        *,
        audit: Any,
        workspace: str | Path,
        config_path: str | Path,
        adapter_override: str = "",
        timeout: int = 20,
        max_breakpoints: int = 100,
        watch_max: int = 20,
        memory_max_bytes: int = 4096,
        threads_max: int = 64,
        remote_enabled: bool = False,
        remote_hosts: str | tuple[str, ...] = (),
        on_state: Callable[[dict[str, Any]], None] | None = None,
        on_output: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._audit = audit
        self.workspace = Path(workspace)
        self.config_path = Path(config_path)
        self._adapter_override = str(adapter_override or "").strip()
        self._timeout = max(1, int(timeout))
        self._max_breakpoints = max(1, int(max_breakpoints))
        self._watch_max = max(1, int(watch_max))
        self._memory_max_bytes = max(16, min(65536, int(memory_max_bytes)))
        self._threads_max = max(1, int(threads_max))
        self._remote_enabled = bool(remote_enabled)
        self._remote_hosts = self._normalize_hosts(remote_hosts)
        self._on_state = on_state
        self._on_output = on_output

        self._lock = threading.RLock()
        self._client: DapClient | None = None
        self._state = "idle"
        self._reason = ""
        self._session_id = ""
        self._adapter = ""
        self._mode = ""
        self._program = ""
        self._file = ""
        self._line = 0
        self._thread_id = 0
        self._started_at = 0.0
        # 断点按文件分组（保持用户给的相对路径，落盘与界面都更好读）。
        self._breakpoints: dict[str, list[Breakpoint]] = {}
        self._launch_configs: list[dict[str, Any]] = []
        # 监视表达式（M18）：**只存表达式**，最近一次求值结果不落盘。
        self._watch: list[str] = []
        # 线程数快照（M18 / C3）：只由 `threads()` 更新，`state()` 不再发请求。
        self._threads_total = 0
        # 最近一次 `stopped` 事件里的 allThreadsStopped（M18 / C3，仅快照）。
        self._all_threads_stopped = False
        self._notice = ""
        self._load_file()

    # ------------------------------------------------------------------ 状态
    def state(self) -> dict[str, Any]:
        """给 `GET /api/debug/state` 的完整快照（不含变量值）。"""
        with self._lock:
            client = self._client
            capabilities = (
                {
                    key: bool(value)
                    for key, value in (client.capabilities if client else {}).items()
                    if key.startswith("supports") and isinstance(value, bool)
                }
                if client is not None
                else {}
            )
            return {
                "state": self._state,
                "sessionId": self._session_id,
                "adapter": self._adapter,
                "mode": self._mode,
                "program": self._program,
                "reason": self._reason,
                "file": self._file,
                "line": self._line,
                "threadId": self._thread_id,
                "breakpoints": [
                    bp.describe()
                    for items in self._breakpoints.values()
                    for bp in items
                ],
                "watchExpressions": list(self._watch),
                "threads": self._threads_total,
                "allThreadsStopped": self._all_threads_stopped,
                "remote": self._remote_snapshot(),
                "launchConfigs": [dict(item) for item in self._launch_configs],
                "capabilities": capabilities,
                "configPath": str(self.config_path),
                "notice": self._notice,
            }

    def adapters(self) -> dict[str, Any]:
        """探测表快照。每次调用都会真的探一次（debugpy 要 import 一次）。"""
        return {
            "override": bool(self._adapter_override),
            "adapters": [info.to_api() for info in detect_all()],
        }

    @property
    def active(self) -> bool:
        with self._lock:
            return self._client is not None

    # ------------------------------------------------------------------ 启动
    def start(
        self,
        *,
        mode: str = "launch",
        program: str = "",
        args: list[str] | None = None,
        cwd: str = "",
        env_keys: list[str] | None = None,
        language: str = "",
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> dict[str, Any]:
        """开始一次调试（launch 或 attach）。失败一律抛 `DebugError`。"""
        mode = "attach" if str(mode).strip().lower() == "attach" else "launch"
        with self._lock:
            if self._client is not None:
                raise DebugError("已有调试会话在运行，请先停止再开始新的调试")
            if mode == "launch" and not str(program or "").strip():
                raise DebugError("缺少 program：请选择要调试的文件或启动配置")
            if mode == "attach" and int(port) <= 0:
                raise DebugError("attach 需要有效的 port")

        program_abs = (
            str(self._resolve(program)) if mode == "launch" and program else ""
        )
        lang = str(language or "").strip().lower() or language_for(program_abs or program)
        info = probe_adapter(lang, self._adapter_override)
        if not info.available:
            raise DebugError(info.reason or "没有可用的调试适配器")

        workdir = str(self._resolve(cwd) if cwd else self.workspace)
        session_id = uuid.uuid4().hex[:12]
        spec = DebugSessionSpec(
            session_id=session_id,
            adapter=info.command or lang,
            argv=info.argv,
            cwd=workdir,
            program=program_abs,
            mode=mode,
            created_at=time.time(),
        )
        client = DapClient(info.argv, workdir, name=spec.adapter, timeout=self._timeout)
        started = time.monotonic()

        with self._lock:
            self._client = client
            self._state = "launching"
            self._reason = "entry"
            self._session_id = session_id
            self._adapter = spec.adapter
            self._mode = mode
            self._program = program_abs
            self._file = ""
            self._line = 0
            self._thread_id = 0
            # 新会话从干净快照开始：线程数与 allThreadsStopped 不能沿用上一轮。
            self._threads_total = 0
            self._all_threads_stopped = False
            self._started_at = started
            payload = self._state_payload("entry")
        self._emit_state(payload)

        client.on_event(self._on_event)
        try:
            client.start(adapter_id=lang or "vibe")
            # `initialized` 是 DAP 的必需事件，但个别适配器发得晚；等一小段，
            # 等不到也继续（setBreakpoints 在多数适配器上允许早于 launch）。
            try:
                client.wait_event("initialized", timeout=min(5.0, float(self._timeout)))
            except DebugError:
                pass

            self._apply_breakpoints(client)
            try:
                client.set_exception_breakpoints(["uncaught"])
            except DebugError:
                pass  # 不支持异常过滤不致命，但绝不假装设置成功

            if mode == "launch":
                launch_args: dict[str, Any] = {
                    "program": program_abs,
                    "cwd": workdir,
                    "args": [str(item) for item in (args or [])],
                }
                env = self._env_from_keys(env_keys or [])
                if env:
                    launch_args["env"] = env
                handle = client.request_async("launch", launch_args)
            else:
                handle = client.request_async(
                    "attach", {"host": str(host or "127.0.0.1"), "port": int(port)}
                )

            # 先写 launch 帧、再发 configurationDone、最后收 launch 响应 —— 顺序
            # 反了会让 debugpy 这类「等配置完成才回 launch」的适配器直接卡死。
            if client.supports("supportsConfigurationDoneRequest"):
                client.configuration_done()
            handle.result()

            with self._lock:
                # 启动响应可能晚于 `stopped` 事件到达（适配器在 launch 响应前
                # 就命中断点）。只有仍停在 launching 才推 running —— 否则会把
                # 已经停下的会话误标成「在跑」，界面上的断点状态就全错了。
                if self._state == "launching":
                    self._state = "running"
                    self._reason = ""
                    payload = self._state_payload("")
                else:
                    payload = None
            if payload is not None:
                self._emit_state(payload)
        except Exception as exc:
            message = str(exc) if isinstance(exc, DebugError) else f"启动调试失败：{exc}"
            self._fail_start(client, session_id, spec.adapter, mode, started, message)
            raise DebugError(message) from exc

        self._audit.record(
            "debug.session",
            session_id=session_id,
            adapter=spec.adapter,
            action=mode,
            reason="user",
            ms=int((time.monotonic() - started) * 1000),
        )
        return self.state()

    def attach(
        self,
        *,
        port: int,
        host: str = "127.0.0.1",
        language: str = "python",
        cwd: str = "",
    ) -> dict[str, Any]:
        # 主机策略集中在 manager 一处（D3）：回环直连，非回环需两道闸。
        checked = self._check_attach_host(host)
        return self.start(
            mode="attach",
            host=checked,
            port=port,
            language=language,
            cwd=cwd,
        )

    def _fail_start(
        self,
        client: DapClient,
        session_id: str,
        adapter: str,
        mode: str,
        started: float,
        message: str,
    ) -> None:
        pid = client.pid
        try:
            client.close()
        except Exception:  # noqa: BLE001 — 收尾失败不能掩盖真正的启动错误
            pass
        if pid:
            kill_tree(pid)
        with self._lock:
            self._client = None
            self._state = "error"
            self._reason = "error"
            self._started_at = 0.0
            payload = self._state_payload("error")
            payload["message"] = message
        self._emit_state(payload)
        self._audit.record(
            "debug.session",
            session_id=session_id,
            adapter=adapter,
            action="launch" if mode == "launch" else "attach",
            reason="error",
            ms=int((time.monotonic() - started) * 1000),
        )

    # ------------------------------------------------------------------ 停止
    def stop(self, reason: str = "user") -> dict[str, Any]:
        """停止调试：先礼后兵（disconnect/terminate）→ 进程树回收 → 审计。"""
        with self._lock:
            client = self._client
            mode = self._mode
        if client is None:
            with self._lock:
                if self._state not in ("idle",):
                    self._state = "idle"
                    self._reason = reason
                    payload = self._state_payload(reason)
                else:
                    payload = None
            if payload is not None:
                self._emit_state(payload)
            return self.state()

        try:
            client.disconnect(terminate_debuggee=(mode == "launch"))
        except DebugError:
            pass
        try:
            client.terminate()
        except DebugError:
            pass  # 适配器未必支持 terminate；进程树回收才是兜底
        self._finalize("idle", reason)
        return self.state()

    def _finalize(self, state: str, reason: str) -> None:
        """回收会话并广播终态。幂等：并发调用只有第一次真正动手。"""
        with self._lock:
            client = self._client
            if client is None:
                return
            self._client = None
            pid = client.pid
            session_id = self._session_id
            adapter = self._adapter
            ms = (
                int((time.monotonic() - self._started_at) * 1000)
                if self._started_at
                else 0
            )
            self._state = state
            self._reason = reason
            self._thread_id = 0
            self._file = ""
            self._line = 0
            self._started_at = 0.0
            payload = self._state_payload(reason)

        if pid:
            kill_tree(pid)
        try:
            client.close()
        except Exception:  # noqa: BLE001 — 已尽力，不能让回收异常冒到调用方
            pass
        self._emit_state(payload)
        self._audit.record(
            "debug.session",
            session_id=session_id,
            adapter=adapter,
            action="stop",
            reason=reason,
            ms=ms,
        )

    # ------------------------------------------------------------------ 事件
    def _on_event(self, name: str, payload: dict[str, Any]) -> None:
        """读线程回调：只更新状态 / 转发事件，**不发 DAP 请求**（会自锁）。"""
        if name == "stopped":
            reason = _STOP_REASON_MAP.get(str(payload.get("reason") or ""), "pause")
            thread_id = int(payload.get("threadId") or 0)
            with self._lock:
                if self._client is None:
                    return
                self._state = "stopped"
                self._reason = reason
                self._thread_id = thread_id
                self._all_threads_stopped = bool(payload.get("allThreadsStopped"))
                self._file = ""
                self._line = 0
            # 取栈顶的 file/line 必须发请求，而这里是读线程 —— 交给短命线程，
            # 否则「等响应」与「读响应」是同一个线程，必然死锁。
            threading.Thread(
                target=self._enrich_stopped,
                args=(reason, thread_id),
                name="dap-enrich",
                daemon=True,
            ).start()
            return

        if name == "output":
            text = str(payload.get("text") or "")
            with self._lock:
                session_id = self._session_id
            out = {
                "sessionId": session_id,
                "category": str(payload.get("category") or "console"),
                "text": text,
            }
            if self._on_output is not None:
                self._on_output(out)
            return

        if name == "exited":
            with self._lock:
                if self._client is None:
                    return
                self._state = "exited"
                self._reason = "exit"
                payload2 = self._state_payload("exit")
            self._emit_state(payload2)
            return

        if name == "terminated":
            self._finalize("terminated", "exit")

    def _enrich_stopped(self, reason: str, thread_id: int) -> None:
        with self._lock:
            client = self._client
        if client is None:
            return
        file, line = "", 0
        if thread_id:
            try:
                body = client.stack_trace(thread_id, levels=1)
                frames = body.get("stackFrames") or []
                if frames:
                    top = frames[0]
                    file = str((top.get("source") or {}).get("path") or "")
                    line = int(top.get("line") or 0)
            except (DebugError, ValueError):
                pass
        with self._lock:
            if self._client is not client or self._state != "stopped":
                return
            self._file = file
            self._line = line
            payload = self._state_payload(reason)
        self._emit_state(payload)

    def _emit_state(self, payload: dict[str, Any]) -> None:
        if self._on_state is not None:
            try:
                self._on_state(payload)
            except Exception:  # noqa: BLE001 — 界面回调异常不能打断调试会话
                pass

    def _state_payload(self, reason: str) -> dict[str, Any]:
        return {
            "sessionId": self._session_id,
            "state": self._state,
            "adapter": self._adapter,
            "reason": reason or self._reason,
            "file": self._file,
            "line": self._line,
            "threadId": self._thread_id,
        }

    # ------------------------------------------------------------------ 断点
    def set_breakpoints(self, file: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        """替换某个文件的断点集合。总数超限**明确拒绝**，不静默丢弃。"""
        rel = str(file or "").strip()
        if not rel:
            raise ValueError("缺少 file")
        if not isinstance(items, list):
            raise ValueError("breakpoints 需为数组")
        clean: list[Breakpoint] = []
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("每个断点需为对象")
            try:
                line = int(item.get("line") or 0)
            except (TypeError, ValueError):
                raise ValueError("断点行号需为整数") from None
            if line <= 0:
                raise ValueError("断点行号需为正整数")
            condition = str(item.get("condition") or "").strip()
            if len(condition) > MAX_CONDITION_CHARS:
                raise ValueError(f"断点条件过长（上限 {MAX_CONDITION_CHARS} 字符）")
            hit_condition = str(item.get("hitCondition") or "").strip()
            if len(hit_condition) > MAX_HIT_CONDITION_CHARS:
                raise ValueError(
                    f"断点命中次数过长（上限 {MAX_HIT_CONDITION_CHARS} 字符）"
                )
            log_message = str(item.get("logMessage") or "").strip()
            if len(log_message) > MAX_LOG_MESSAGE_CHARS:
                raise ValueError(
                    f"断点日志模板过长（上限 {MAX_LOG_MESSAGE_CHARS} 字符）"
                )
            clean.append(
                Breakpoint(
                    file=rel,
                    line=line,
                    condition=condition,
                    hit_condition=hit_condition,
                    log_message=log_message,
                )
            )

        with self._lock:
            old = self._breakpoints.get(rel, [])
            total = sum(len(group) for group in self._breakpoints.values())
            if total - len(old) + len(clean) > self._max_breakpoints:
                raise DebugError(
                    f"断点总数超过上限 {self._max_breakpoints}，请先删除一些断点"
                )
            if clean:
                self._breakpoints[rel] = clean
            else:
                self._breakpoints.pop(rel, None)
            client = self._client
            active = client is not None and self._state in ("running", "stopped")
        self._save_file()
        if active and client is not None:
            self._send_breakpoints(client, rel, clean)
        with self._lock:
            groups = [bp.describe() for bp in self._breakpoints.get(rel, [])]
        return {"file": rel, "breakpoints": groups}

    def _send_breakpoints(
        self, client: DapClient, rel: str, breakpoints: list[Breakpoint]
    ) -> None:
        # 增强字段按存在性透传（空串由客户端过滤，避免被当成「恒不命中」）。
        payload = [
            {
                "line": bp.line,
                "condition": bp.condition,
                "hitCondition": bp.hit_condition,
                "logMessage": bp.log_message,
            }
            for bp in breakpoints
        ]
        try:
            body = client.set_breakpoints(str(self._resolve(rel)), payload)
        except DebugError as exc:
            raise ValueError(str(exc)) from None
        verified = body.get("breakpoints") or []
        if not isinstance(verified, list):
            return
        with self._lock:
            current = self._breakpoints.get(rel)
            if current is None or len(current) != len(verified):
                return
            # 只更新内存里的 verified（运行态），不落盘：下次启动要重新问适配器。
            self._breakpoints[rel] = [
                Breakpoint(
                    file=bp.file,
                    line=bp.line,
                    condition=bp.condition,
                    hit_condition=bp.hit_condition,
                    log_message=bp.log_message,
                    verified=bool((item or {}).get("verified")),
                )
                for bp, item in zip(current, verified)
            ]

    def _apply_breakpoints(self, client: DapClient) -> None:
        with self._lock:
            groups = {rel: list(items) for rel, items in self._breakpoints.items()}
        for rel, items in groups.items():
            self._send_breakpoints(client, rel, items)

    # ------------------------------------------------------------------ 查询
    def _require_client(self) -> DapClient:
        with self._lock:
            client = self._client
        if client is None:
            raise DebugError("没有活动的调试会话")
        return client

    def threads(self) -> dict[str, Any]:
        body = self._require_client().threads()
        threads = []
        for item in body.get("threads") or []:
            if isinstance(item, dict):
                threads.append(
                    {"id": int(item.get("id") or 0), "name": str(item.get("name") or "")}
                )
        total = len(threads)
        truncated = total > self._threads_max
        with self._lock:
            self._threads_total = total
        return {
            "threads": threads[: self._threads_max],
            "total": total,
            "truncated": truncated,
            "limit": self._threads_max,
        }

    def stack(
        self, thread_id: int, *, start: int = 0, levels: int = MAX_STACK_FRAMES
    ) -> dict[str, Any]:
        try:
            tid = int(thread_id)
        except (TypeError, ValueError):
            raise ValueError("threadId 需为整数") from None
        if tid <= 0:
            raise ValueError("threadId 需为正整数")
        depth = max(1, min(int(levels or MAX_STACK_FRAMES), MAX_STACK_FRAMES))
        body = self._require_client().stack_trace(tid, start_frame=start, levels=depth)
        frames: list[StackFrame] = []
        for item in body.get("stackFrames") or []:
            if not isinstance(item, dict):
                continue
            source = item.get("source") or {}
            frames.append(
                StackFrame(
                    id=int(item.get("id") or 0),
                    name=str(item.get("name") or ""),
                    file=str(source.get("path") or ""),
                    line=int(item.get("line") or 0),
                    column=int(item.get("column") or 0),
                )
            )
        return {"frames": [frame.describe() for frame in frames]}

    def scopes(self, frame_id: int) -> dict[str, Any]:
        try:
            fid = int(frame_id)
        except (TypeError, ValueError):
            raise ValueError("frameId 需为整数") from None
        if fid <= 0:
            raise ValueError("frameId 需为正整数")
        body = self._require_client().scopes(fid)
        scopes = [
            Scope(
                name=str(item.get("name") or ""),
                variables_reference=int(item.get("variablesReference") or 0),
                expensive=bool(item.get("expensive")),
                is_register=self._is_register_scope(str(item.get("name") or "")),
            )
            for item in (body.get("scopes") or [])
            if isinstance(item, dict)
        ]
        # 寄存器作用域置顶（M18 / C5）：适配器以普通作用域形式暴露寄存器，
        # 这里只调整顺序与标注，**不伪造任何寄存器数据**。
        scopes.sort(key=lambda scope: 0 if scope.is_register else 1)
        return {"scopes": [scope.describe() for scope in scopes]}

    def variables(
        self, variables_reference: int, *, start: int = 0, count: int = 100
    ) -> dict[str, Any]:
        """按句柄懒取变量：**不拉全树**，单次有上限。"""
        try:
            ref = int(variables_reference)
        except (TypeError, ValueError):
            raise ValueError("variablesReference 需为整数") from None
        if ref <= 0:
            raise ValueError("variablesReference 需为正整数")
        limit = max(0, min(int(count or 0), MAX_VARIABLES_PER_CALL))
        body = self._require_client().variables(ref, start=start, count=limit)
        variables = [
            Variable(
                name=str(item.get("name") or ""),
                value=str(item.get("value") or ""),
                type=str(item.get("type") or ""),
                variables_reference=int(item.get("variablesReference") or 0),
                memory_reference=str(item.get("memoryReference") or ""),
            )
            for item in (body.get("variables") or [])
            if isinstance(item, dict)
        ]
        return {
            "variables": [var.to_api() for var in variables],
            "count": len(variables),
            "limit": limit,
        }

    def evaluate(self, expression: str, frame_id: int = 0) -> dict[str, Any]:
        expr = str(expression or "").strip()
        if not expr:
            raise ValueError("缺少 expression")
        if len(expr) > 2000:
            raise ValueError("expression 过长（上限 2000 字符）")
        try:
            fid = int(frame_id or 0)
        except (TypeError, ValueError):
            raise ValueError("frameId 需为整数") from None
        body = self._require_client().evaluate(expr, fid)
        # 求值结果是**会话内数据**：只走端点响应，不进事件与审计。
        return {
            "result": str(body.get("result") or ""),
            "type": str(body.get("type") or ""),
            "variablesReference": int(body.get("variablesReference") or 0),
        }

    # ------------------------------------------------------------- watch（M18）
    def set_watch(self, items: Any) -> dict[str, Any]:
        """整份替换监视表达式（**只落表达式**，不落求值结果）。"""
        watch = self._validate_watch(items)
        with self._lock:
            self._watch = watch
        self._save_file()
        return {"watchExpressions": list(watch)}

    def evaluate_watch(self, frame_id: int = 0) -> dict[str, Any]:
        """逐条重算 watch：单条失败不拖垮整批，结果只走端点响应。"""
        try:
            fid = int(frame_id or 0)
        except (TypeError, ValueError):
            raise ValueError("frameId 需为整数") from None
        with self._lock:
            expressions = list(self._watch)
        client = self._require_client()
        results: list[dict[str, Any]] = []
        for expression in expressions:
            try:
                body = client.evaluate(expression, fid)
                results.append(
                    WatchExpression(
                        expression=expression,
                        result=str(body.get("result") or ""),
                        type=str(body.get("type") or ""),
                    ).to_api()
                )
            except DebugError as exc:
                # 单条失败要如实标红，但不能让其余表达式一起失败。
                results.append(
                    WatchExpression(expression=expression, error=str(exc)).to_api()
                )
        return {"watchExpressions": results}

    # ------------------------------------------------------------ 内存（M18）
    def memory(
        self, memory_reference: str, *, offset: int = 0, count: int = 256
    ) -> dict[str, Any]:
        """只读内存视图：解码 base64，按字节上限截断，hex 只走端点响应。"""
        ref = str(memory_reference or "").strip()
        if not ref:
            raise ValueError("缺少 memoryReference")
        try:
            off = int(offset or 0)
        except (TypeError, ValueError):
            raise ValueError("offset 需为整数") from None
        if off < 0:
            raise ValueError("offset 需为非负整数")
        try:
            requested = int(count or 0)
        except (TypeError, ValueError):
            raise ValueError("count 需为整数") from None
        if requested <= 0:
            raise ValueError("count 需为正整数")
        limit = min(requested, self._memory_max_bytes)
        client = self._require_client()
        if not client.supports("supportsReadMemoryRequest"):
            raise ValueError(
                "当前调试适配器不支持内存读取（未声明 supportsReadMemoryRequest）"
            )
        body = client.read_memory(ref, offset=off, count=limit)
        raw = str(body.get("data") or body.get("bytes") or "")
        try:
            decoded = base64.b64decode(raw) if raw else b""
        except (ValueError, binascii.Error) as exc:
            raise ValueError(f"适配器返回的内存数据不是合法 base64：{exc}") from None
        truncated = len(decoded) > self._memory_max_bytes
        if truncated:
            decoded = decoded[: self._memory_max_bytes]
        return {
            "address": str(body.get("address") or ref),
            "offset": off,
            "count": len(decoded),
            "bytes": len(decoded),
            "hex": decoded.hex(),
            "unreadableBytes": int(body.get("unreadableBytes") or 0),
            "truncated": truncated,
        }

    # ------------------------------------------------------------------ 动作
    def action(self, action: str, thread_id: int = 0) -> dict[str, Any]:
        name = str(action or "").strip()
        client = self._require_client()
        try:
            tid = int(thread_id or 0)
        except (TypeError, ValueError):
            raise ValueError("threadId 需为整数") from None
        if tid <= 0:
            with self._lock:
                tid = self._thread_id
        if tid <= 0 and name != "continue":
            raise ValueError("缺少 threadId（尚未停在任何线程上）")

        if name == "continue":
            body = client.resume(tid)
            with self._lock:
                self._state = "running"
                self._reason = ""
                self._file = ""
                self._line = 0
                self._thread_id = 0
                self._all_threads_stopped = False
                payload = self._state_payload("")
            self._emit_state(payload)
            return {"ok": True, "allThreadsContinued": bool(body.get("allThreadsContinued"))}
        if name == "next":
            client.next_step(tid)
        elif name == "stepIn":
            client.step_in(tid)
        elif name == "stepOut":
            client.step_out(tid)
        elif name == "pause":
            client.pause(tid)
        else:
            raise ValueError(f"未知调试动作：{name}")
        return {"ok": True, "action": name, "threadId": tid}

    # ------------------------------------------------------------------ 配置
    def config_get(self) -> dict[str, Any]:
        with self._lock:
            return {
                "configPath": str(self.config_path),
                "launchConfigs": [dict(item) for item in self._launch_configs],
                "breakpoints": [
                    bp.describe()
                    for items in self._breakpoints.values()
                    for bp in items
                ],
                "watchExpressions": list(self._watch),
                "remote": self._remote_snapshot(),
                "notice": self._notice,
            }

    def config_put(self, body: dict[str, Any]) -> dict[str, Any]:
        """覆盖写 launch 配置与断点。整份校验通过才落盘（不做部分写入）。"""
        if not isinstance(body, dict):
            raise ValueError("配置需为对象")
        launch_configs = self._validate_launch_configs(body.get("launchConfigs"))
        breakpoints = self._validate_breakpoints(body.get("breakpoints"))
        if len(breakpoints) > self._max_breakpoints:
            raise ValueError(f"断点总数超过上限 {self._max_breakpoints}")
        with self._lock:
            self._launch_configs = launch_configs
            self._breakpoints = {}
            for bp in breakpoints:
                self._breakpoints.setdefault(bp.file, []).append(bp)
        self._save_file()
        return self.config_get()

    @staticmethod
    def _validate_launch_configs(raw: Any) -> list[dict[str, Any]]:
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise ValueError("launchConfigs 需为数组")
        if len(raw) > MAX_LAUNCH_CONFIGS:
            raise ValueError(f"launchConfigs 最多 {MAX_LAUNCH_CONFIGS} 条")
        out: list[dict[str, Any]] = []
        for index, item in enumerate(raw):
            if not isinstance(item, dict):
                raise ValueError(f"launchConfigs[{index}] 需为对象")
            name = str(item.get("name") or "").strip()
            if not name:
                raise ValueError(f"launchConfigs[{index}] 缺少 name")
            mode = str(item.get("mode") or "launch").strip().lower()
            if mode not in ("launch", "attach"):
                raise ValueError(f"launchConfigs[{index}] 的 mode 需为 launch/attach")
            args = item.get("args") or []
            if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                raise ValueError(f"launchConfigs[{index}] 的 args 需为字符串数组")
            env_keys = item.get("envKeys") or []
            if not isinstance(env_keys, list):
                raise ValueError(f"launchConfigs[{index}] 的 envKeys 需为数组")
            clean_env: list[str] = []
            for key in env_keys:
                text = str(key or "").strip()
                if not text:
                    continue
                if not text.replace("_", "").isalnum() or text[0].isdigit():
                    raise ValueError(f"launchConfigs[{index}] 的 envKeys 含非法键名：{text}")
                clean_env.append(text)
            out.append(
                {
                    "name": name,
                    "language": str(item.get("language") or "").strip().lower(),
                    "program": str(item.get("program") or "").strip(),
                    "args": [str(a) for a in args],
                    "cwd": str(item.get("cwd") or "").strip(),
                    # **只落键名**：环境变量的值往往是密钥，绝不写进工作区文件。
                    "envKeys": clean_env,
                    "mode": mode,
                }
            )
        return out

    @staticmethod
    def _validate_breakpoints(raw: Any) -> list[Breakpoint]:
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise ValueError("breakpoints 需为数组")
        out: list[Breakpoint] = []
        for index, item in enumerate(raw):
            if not isinstance(item, dict):
                raise ValueError(f"breakpoints[{index}] 需为对象")
            file = str(item.get("file") or "").strip()
            if not file:
                raise ValueError(f"breakpoints[{index}] 缺少 file")
            try:
                line = int(item.get("line") or 0)
            except (TypeError, ValueError):
                raise ValueError(f"breakpoints[{index}] 的 line 需为整数") from None
            if line <= 0:
                raise ValueError(f"breakpoints[{index}] 的 line 需为正整数")
            condition = str(item.get("condition") or "").strip()
            if len(condition) > MAX_CONDITION_CHARS:
                raise ValueError(f"breakpoints[{index}] 的条件过长")
            hit_condition = str(item.get("hitCondition") or "").strip()
            if len(hit_condition) > MAX_HIT_CONDITION_CHARS:
                raise ValueError(f"breakpoints[{index}] 的命中次数过长")
            log_message = str(item.get("logMessage") or "").strip()
            if len(log_message) > MAX_LOG_MESSAGE_CHARS:
                raise ValueError(f"breakpoints[{index}] 的日志模板过长")
            out.append(
                Breakpoint(
                    file=file,
                    line=line,
                    condition=condition,
                    hit_condition=hit_condition,
                    log_message=log_message,
                )
            )
        return out

    # ------------------------------------------------------------------ 文件
    def _load_file(self) -> None:
        """读 `debug.json`。读不到 / 坏了 → 空配置 + notice，不让面板打不开。"""
        path = self.config_path
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self._notice = f"调试配置无法读取（已按空配置处理）：{exc}"
            return
        if not isinstance(data, dict):
            self._notice = "调试配置不是对象（已按空配置处理）"
            return
        skipped = 0
        try:
            self._launch_configs = self._validate_launch_configs(
                data.get("launchConfigs")
            )
        except ValueError:
            self._launch_configs = []
            skipped += 1
        try:
            items = self._validate_breakpoints(data.get("breakpoints"))
        except ValueError:
            items = []
            skipped += 1
        self._breakpoints = {}
        for bp in items:
            self._breakpoints.setdefault(bp.file, []).append(bp)
        try:
            self._watch = self._validate_watch(data.get("watchExpressions"))
        except ValueError:
            self._watch = []
            skipped += 1
        if skipped:
            self._notice = f"调试配置有 {skipped} 个区块不合法（已跳过）"

    def _save_file(self) -> None:
        """原子写 `debug.json`（宿主资产，不走模型写盘通道）。"""
        with self._lock:
            payload = {
                "launchConfigs": [dict(item) for item in self._launch_configs],
                "breakpoints": [
                    bp.describe()
                    for items in self._breakpoints.values()
                    for bp in items
                ],
                # watch 只存表达式：求值结果可能含变量值，绝不落盘。
                "watchExpressions": list(self._watch),
            }
        path = self.config_path
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        handle = tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=".debug-",
            suffix=".tmp",
            delete=False,
        )
        temp_path = handle.name
        try:
            with handle:
                handle.write(text)
            os.replace(temp_path, path)
        except OSError:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise

    # ------------------------------------------------------------------ 工具
    def _validate_watch(self, raw: Any) -> list[str]:
        """监视表达式整份校验：非空、长度有界、条数有界；**不去重、不排序**。"""
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise ValueError("watchExpressions 需为数组")
        if len(raw) > self._watch_max:
            raise ValueError(f"监视表达式最多 {self._watch_max} 条")
        out: list[str] = []
        for index, item in enumerate(raw):
            text = str(item or "").strip()
            if not text:
                raise ValueError(f"watchExpressions[{index}] 不能为空")
            if len(text) > MAX_WATCH_CHARS:
                raise ValueError(
                    f"watchExpressions[{index}] 过长（上限 {MAX_WATCH_CHARS} 字符）"
                )
            out.append(text)
        return out

    @staticmethod
    def _is_register_scope(name: str) -> bool:
        lowered = str(name or "").strip().lower()
        return "register" in lowered or "寄存器" in name

    @staticmethod
    def _normalize_host(value: str) -> str:
        """host 归一化：小写、去空白、去方括号（`[::1]` → `::1`）。"""
        text = str(value or "").strip().lower()
        if text.startswith("[") and text.endswith("]"):
            text = text[1:-1].strip()
        return text

    @classmethod
    def _normalize_hosts(cls, hosts: str | tuple[str, ...] | list[str]) -> tuple[str, ...]:
        raw = hosts.split(",") if isinstance(hosts, str) else list(hosts or ())
        out: list[str] = []
        for item in raw:
            text = cls._normalize_host(str(item or ""))
            if text and text not in out:
                out.append(text)
        return tuple(out)

    @staticmethod
    def _is_loopback(host: str) -> bool:
        if host in ("", "localhost"):
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    def _check_attach_host(self, host: str) -> str:
        """远程 attach 信任边界（M18 / ADR-047）。

        回环 / 空 host 直接放行（ADR-014）；非回环必须**同时**满足
        「远程已启用」与「在允许列表内」，否则给人话原因，**不改写 host**。
        """
        text = self._normalize_host(host)
        if self._is_loopback(text):
            return text or "127.0.0.1"
        if not self._remote_enabled:
            raise DebugError(
                f"拒绝附加到远程主机 {text}：远程调试默认关闭"
                "（需设置 VIBE_DEBUG_REMOTE=1）"
            )
        if text not in self._remote_hosts:
            raise DebugError(
                f"拒绝附加到远程主机 {text}：不在允许列表内"
                "（VIBE_DEBUG_REMOTE_HOSTS）"
            )
        return text

    def _remote_snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self._remote_enabled,
            "hosts": list(self._remote_hosts),
        }

    def _resolve(self, value: str) -> Path:
        path = Path(str(value or ""))
        return path if path.is_absolute() else (self.workspace / path)

    @staticmethod
    def _env_from_keys(keys: list[str]) -> dict[str, str]:
        """从**当前进程环境**取这些键的值（配置文件里只存键名）。"""
        env: dict[str, str] = {}
        for key in keys:
            text = str(key or "").strip()
            if text and text in os.environ:
                env[text] = os.environ[text]
        return env


__all__ = ["DebugManager", "MAX_STACK_FRAMES", "MAX_VARIABLES_PER_CALL"]
