"""零依赖 DAP 客户端（M17 / B1–B4）—— 用标准库跟调试适配器说话。

DAP 与 LSP 是同一个协议族：`Content-Length: N\\r\\n\\r\\n` + JSON 正文。
区别只在消息形状：

| | LSP | DAP |
|---|---|---|
| 请求 | `{"jsonrpc":"2.0","id":1,"method":...,"params":...}` | `{"seq":1,"type":"request","command":...,"arguments":...}` |
| 响应 | `{"jsonrpc":"2.0","id":1,"result":...}` | `{"seq":N,"type":"response","request_seq":1,"success":true,"body":...}` |
| 通知 | `{"jsonrpc":"2.0","method":...}` | `{"seq":N,"type":"event","event":...,"body":...}` |

## 四条必须做对的细节

1. **按 `Content-Length` 分帧，不能按行读。** 调试输出、变量值里含换行是常态。
2. **后台读线程 + 请求配对。** 适配器会主动推 `stopped` / `output` / `terminated`；
   读写耦合会死锁（你在等响应，它先要推事件）。读线程统一消费：
   `response` 配对给等待方，`event` 投给事件队列与上层回调。
3. **请求超时必须抛错，不能静默返回空。** 调试命令静默失败会让界面显示
   「已继续」但其实没继续 —— 这种**假成功**比报错更糟。
4. **`shell=False` + `scrub_env()` + argv 数组。** 与 `run_command` / LSP 同口径。

## 边界（B4）

本层只做**归一化**：把 `stopped.reason / threadId / hitBreakpointIds`、
`output.category / text`、`exited.exitCode`、`terminated` 变成字典交给上层。
**不打印、不落盘、不写审计** —— 变量值与调试输出正文由端点响应直接回界面，
一个字符都不进事件（`debug.output.text` 除外：那是界面要显示的程序输出，
但它同样不进审计）。
"""

from __future__ import annotations

import json
import subprocess
import threading
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..tools.shell import scrub_env


class DebugError(RuntimeError):
    """调试适配器不可用、超时或返回了失败。错误信息面向开发者/日志。"""


@dataclass
class _Pending:
    event: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: str = ""


def normalize_event(name: str, body: dict[str, Any]) -> dict[str, Any]:
    """把 DAP 事件归一化成界面能直接消费的形状。

    只取**元数据**：位置、原因枚举、计数与程序输出。**不在这里读源码** ——
    源码要读也是 manager 按 `file/line` 现读，且只走端点响应。
    """
    body = body if isinstance(body, dict) else {}
    if name == "stopped":
        return {
            "kind": "stopped",
            "state": "stopped",
            "reason": str(body.get("reason") or ""),
            "threadId": int(body.get("threadId") or 0),
            "hitBreakpointIds": list(body.get("hitBreakpointIds") or []),
            "allThreadsStopped": bool(body.get("allThreadsStopped")),
        }
    if name == "output":
        text = str(body.get("text") or "")
        return {
            "kind": "output",
            "category": str(body.get("category") or "console"),
            "text": text,
            "chars": len(text),
        }
    if name == "exited":
        return {"kind": "exited", "exitCode": int(body.get("exitCode") or 0)}
    if name == "terminated":
        return {"kind": "terminated", "terminated": True}
    if name == "continued":
        return {
            "kind": "continued",
            "threadId": int(body.get("threadId") or 0),
            "allThreadsContinued": bool(body.get("allThreadsContinued")),
        }
    if name == "breakpoint":
        bp = body.get("breakpoint") or {}
        return {
            "kind": "breakpoint",
            "reason": str(body.get("reason") or ""),
            "file": str(bp.get("source", {}).get("path") or ""),
            "line": int(bp.get("line") or 0),
            "verified": bool(bp.get("verified")),
        }
    if name == "thread":
        # M18：线程启停只回 id 与原因，线程名要另外发 `threads` 才有 ——
        # 事件里不放名字，避免和线程列表快照出现两份可能不一致的数据。
        return {
            "kind": "thread",
            "reason": str(body.get("reason") or ""),
            "threadId": int(body.get("threadId") or 0),
        }
    return {"kind": name or "unknown"}


class DapRequest:
    """一条已写出、尚未等响应的请求（`request_async` 返回它）。

    为什么需要异步句柄：DAP 的启动握手是
    `initialize → initialized 事件 → setBreakpoints → launch → configurationDone`，
    而部分适配器（debugpy）要等 `configurationDone` 才回 `launch` 的响应。
    如果同步等 launch，就会永远等不到 —— 所以先写出帧、再发 configurationDone、
    最后回来收结果。
    """

    def __init__(
        self,
        client: "DapClient",
        command: str,
        request_seq: int,
        pending: _Pending,
        timeout: float,
    ) -> None:
        self._client = client
        self.command = command
        self.seq = request_seq
        self._pending = pending
        self._timeout = timeout

    def result(self, timeout: float | None = None) -> dict[str, Any]:
        """等响应。超时/失败一律抛 `DebugError`（拒绝假成功）。"""
        wait = self._timeout if timeout is None else float(timeout)
        pending = self._pending
        if not pending.event.wait(timeout=wait):
            with self._client._lock:
                self._client._pending.pop(self.seq, None)
            raise DebugError(
                f"{self._client.name} 在 {wait:g} 秒内没有响应 {self.command}"
            )
        with self._client._lock:
            self._client._pending.pop(self.seq, None)
            error = pending.error
            result = pending.result
        if error:
            raise DebugError(f"{self._client.name} 处理 {self.command} 失败：{error}")
        return result if isinstance(result, dict) else {}


class DapClient:
    """一个调试适配器进程 + 一条 DAP 会话。

    所有写操作走同一把写锁（避免两个请求的字节交错），
    挂起请求与事件队列在 `self._lock` 下维护。
    """

    def __init__(
        self,
        argv: tuple[str, ...] | list[str],
        cwd: str | Path,
        *,
        name: str = "",
        timeout: float = 20.0,
    ) -> None:
        if not argv:
            raise DebugError("调试适配器 argv 为空")
        self.argv = tuple(argv)
        self.cwd = str(cwd)
        self.name = name or Path(self.argv[0]).name
        self.timeout = float(timeout)

        self.capabilities: dict[str, Any] = {}
        self._proc: subprocess.Popen[bytes] | None = None
        self._reader: threading.Thread | None = None
        self._write_lock = threading.Lock()
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._pending: dict[int, _Pending] = {}
        self._seq = 0
        self._closed = False
        self._failure = ""
        # 事件队列：适配器随时可能推事件，而等待方可能晚一步才开始等。
        # 留一小段历史，既解决「initialized 在 initialize 响应前就到了」的竞态，
        # 也不至于把整场调试的输出无限攒在内存里（有上限、先进先出）。
        self._events: deque[tuple[str, dict[str, Any]]] = deque(maxlen=200)
        self._handlers: list[Callable[[str, dict[str, Any]], None]] = []

    # ------------------------------------------------------------------ 生命周期
    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def failure(self) -> str:
        with self._lock:
            return self._failure

    @property
    def pid(self) -> int | None:
        """适配器进程 pid（供 manager 做进程树回收）。"""
        proc = self._proc
        return proc.pid if proc is not None else None

    def on_event(self, handler: Callable[[str, dict[str, Any]], None]) -> None:
        """注册一个事件回调（在读线程里调用，必须自己吞异常）。"""
        with self._lock:
            self._handlers.append(handler)

    def start(
        self,
        *,
        adapter_id: str = "vibe",
        client_id: str = "vibe-agent-core",
        lines_start_at_1: bool = True,
        columns_start_at_1: bool = True,
        path_format: str = "path",
    ) -> dict[str, Any]:
        """启动进程并完成 `initialize` 握手，返回（并保存）capabilities。"""
        if self._proc is not None:
            raise DebugError("客户端已经启动")
        try:
            self._proc = subprocess.Popen(  # noqa: S603 — argv 数组 + shell=False
                list(self.argv),
                cwd=self.cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=scrub_env(),
                shell=False,
                bufsize=0,
            )
        except FileNotFoundError as exc:
            raise DebugError(f"调试适配器无法启动（文件不存在）：{self.argv[0]}") from exc
        except OSError as exc:
            raise DebugError(f"调试适配器启动失败：{exc}") from exc

        self._reader = threading.Thread(
            target=self._read_loop, name=f"dap-{self.name}", daemon=True
        )
        self._reader.start()

        result = self.send(
            "initialize",
            {
                "clientID": client_id,
                "clientName": "vibe-agent-core",
                "adapterID": adapter_id,
                "linesStartAt1": bool(lines_start_at_1),
                "columnsStartAt1": bool(columns_start_at_1),
                "pathFormat": path_format,
                "supportsRunInTerminalRequest": False,
                "supportsVariableType": True,
                # M18 真的实现了变量分页与只读内存视图，这里如实声明；
                # 未声明的适配器仍会在调用时由上层给出人话错误，不假成功。
                "supportsVariablePaging": True,
                "supportsMemoryReferences": True,
                "supportsInvalidatedEvent": False,
            },
        )
        with self._lock:
            self.capabilities = dict(result or {})
        return dict(result or {})

    def close(self) -> None:
        """尽力优雅收尾：关 stdin → 等退出 → terminate → kill。幂等。

        进程树回收（被调试程序是适配器的子进程）由 `DebugManager` 负责 ——
        本层只管自己这一个进程，避免与终端模块的回收逻辑各写一份。
        """
        proc = self._proc
        if proc is None:
            with self._lock:
                self._closed = True
            return
        try:
            if proc.poll() is None:
                try:
                    if proc.stdin is not None:
                        proc.stdin.close()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
        finally:
            reader = self._reader
            if reader is not None and reader is not threading.current_thread():
                reader.join(timeout=1.0)
            for stream in (proc.stdin, proc.stdout):
                try:
                    if stream is not None:
                        stream.close()
                except OSError:
                    pass
            with self._cond:
                self._closed = True
                self._proc = None
                for pending in self._pending.values():
                    pending.error = pending.error or "调试适配器已关闭"
                    pending.event.set()
                self._pending.clear()
                self._cond.notify_all()

    # ------------------------------------------------------------------ 收发
    def send(
        self, command: str, arguments: dict[str, Any] | None = None, *, timeout: float | None = None
    ) -> dict[str, Any]:
        """发一条 DAP 请求并等响应。超时/失败一律抛 `DebugError`（拒绝假成功）。"""
        return self.request_async(command, arguments, timeout=timeout).result()

    def request_async(
        self,
        command: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> DapRequest:
        """写出请求但不立刻等响应（见 `DapRequest` 的启动握手说明）。"""
        wait = self.timeout if timeout is None else float(timeout)
        with self._write_lock:
            with self._lock:
                if self._closed or self._proc is None:
                    raise DebugError(self._failure or "调试适配器未启动或已关闭")
                self._seq += 1
                request_seq = self._seq
                pending = _Pending()
                self._pending[request_seq] = pending
            self._send(
                {
                    "seq": request_seq,
                    "type": "request",
                    "command": command,
                    "arguments": arguments or {},
                }
            )
        return DapRequest(self, command, request_seq, pending, wait)

    def _send(self, message: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise DebugError("调试适配器标准输入不可写")
        body = json.dumps(message, ensure_ascii=False).encode("utf-8")
        frame = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
        try:
            proc.stdin.write(frame)
            proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            self._die(f"向 {self.name} 写入失败：{exc}")
            raise DebugError(f"向 {self.name} 写入失败：{exc}") from exc

    def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        stream = proc.stdout
        try:
            while True:
                length = self._read_headers(stream)
                if length is None:
                    break
                if length <= 0:
                    continue
                body = self._read_exactly(stream, length)
                if body is None:
                    break
                try:
                    message = json.loads(body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue  # 畸形帧：跳过，但不因此杀掉整个会话
                self._dispatch(message)
        except OSError:
            pass
        finally:
            self._die("调试适配器进程已退出")

    @staticmethod
    def _read_headers(stream: Any) -> int | None:
        """读头部直到空行，返回 `Content-Length`；流结束返回 None。"""
        length = -1
        while True:
            line = stream.readline()
            if not line:
                return None
            if line in (b"\r\n", b"\n"):
                break
            key, _, value = line.decode("ascii", "replace").partition(":")
            if key.strip().lower() == "content-length":
                try:
                    length = int(value.strip())
                except ValueError:
                    length = -1
        return length

    @staticmethod
    def _read_exactly(stream: Any, size: int) -> bytes | None:
        chunks: list[bytes] = []
        remaining = size
        while remaining > 0:
            chunk = stream.read(remaining)
            if not chunk:
                return None
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _dispatch(self, message: dict[str, Any]) -> None:
        if not isinstance(message, dict):
            return
        kind = message.get("type")
        if kind == "response":
            try:
                request_seq = int(message.get("request_seq"))
            except (TypeError, ValueError):
                return
            with self._lock:
                pending = self._pending.get(request_seq)
                if pending is None:
                    return
                if message.get("success") is False:
                    pending.error = str(
                        message.get("message")
                        or (message.get("body") or {}).get("error", {}).get("format")
                        or "适配器返回 success=false"
                    )
                else:
                    pending.result = message.get("body")
                pending.event.set()
            return

        if kind == "event":
            name = str(message.get("event") or "")
            body = message.get("body")
            payload = normalize_event(name, body if isinstance(body, dict) else {})
            with self._cond:
                self._events.append((name, payload))
                self._cond.notify_all()
            # 回调在锁外调用：监听器里可能再发请求，持锁会死锁。
            for handler in list(self._handlers):
                try:
                    handler(name, payload)
                except Exception:
                    # 监听器异常不能杀掉读线程 —— 否则一条坏回调会废掉整场调试。
                    continue
            return

        if kind == "request":
            # 反向请求（如 runInTerminal / startDebugging）。本轮不支持：
            # 明确回失败，而不是装死让适配器等到超时。
            try:
                with self._write_lock:
                    self._send(
                        {
                            "seq": self._next_seq(),
                            "type": "response",
                            "request_seq": int(message.get("seq") or 0),
                            "command": str(message.get("command") or ""),
                            "success": False,
                            "message": "vibe 不支持调试适配器的反向请求",
                        }
                    )
            except DebugError:
                pass

    def _next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def _die(self, reason: str) -> None:
        with self._cond:
            self._closed = True
            self._failure = reason
            for pending in self._pending.values():
                pending.error = pending.error or reason
                pending.event.set()
            self._pending.clear()
            self._cond.notify_all()

    # ------------------------------------------------------------------ 事件
    def wait_event(
        self,
        name: str,
        *,
        timeout: float | None = None,
        predicate: Callable[[dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        """等一个事件（**消费掉**它）。历史里已有就立即返回，避免竞态丢事件。"""
        wait = self.timeout if timeout is None else float(timeout)
        deadline = _monotonic() + wait
        with self._cond:
            while True:
                for index, (event_name, payload) in enumerate(self._events):
                    if event_name == name and (predicate is None or predicate(payload)):
                        del self._events[index]
                        return payload
                if self._closed:
                    raise DebugError(self._failure or "调试适配器已关闭")
                remaining = deadline - _monotonic()
                if remaining <= 0:
                    raise DebugError(f"{self.name} 在 {wait:g} 秒内没有收到事件 {name}")
                self._cond.wait(remaining)

    # ------------------------------------------------------------------ DAP 请求面
    def launch(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return self.send("launch", arguments)

    def attach(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return self.send("attach", arguments)

    def set_breakpoints(self, source_path: str, breakpoints: list[dict[str, Any]]) -> dict[str, Any]:
        # 按**存在性**透传增强字段：空串不下发 —— 个别适配器会把空 condition
        # 当成「恒不命中」，等于悄悄废掉断点。
        payload: list[dict[str, Any]] = []
        for item in breakpoints:
            entry: dict[str, Any] = {"line": int(item.get("line") or 0)}
            for key in ("condition", "hitCondition", "logMessage"):
                value = str(item.get(key) or "").strip()
                if value:
                    entry[key] = value
            payload.append(entry)
        return self.send(
            "setBreakpoints",
            {
                "source": {"path": source_path},
                # `breakpoints` 即使为空也要发：那是「清空这个文件的所有断点」。
                "breakpoints": payload,
                "lines": [int(item.get("line") or 0) for item in breakpoints],
                "sourceModified": False,
            },
        )

    def set_exception_breakpoints(self, filters: list[str] | None = None) -> dict[str, Any]:
        return self.send(
            "setExceptionBreakpoints", {"filters": list(filters or ["uncaught"])}
        )

    def configuration_done(self) -> dict[str, Any]:
        return self.send("configurationDone", {})

    def threads(self) -> dict[str, Any]:
        return self.send("threads")

    def stack_trace(self, thread_id: int, *, start_frame: int = 0, levels: int = 20) -> dict[str, Any]:
        return self.send(
            "stackTrace",
            {
                "threadId": int(thread_id),
                "startFrame": max(0, int(start_frame)),
                "levels": max(1, int(levels)),
            },
        )

    def scopes(self, frame_id: int) -> dict[str, Any]:
        return self.send("scopes", {"frameId": int(frame_id)})

    def variables(self, variables_reference: int, *, start: int = 0, count: int = 100) -> dict[str, Any]:
        # 懒取 + 单次上限：不做「一次拉全树」，否则一个大字典能把界面与内存一起拉爆。
        return self.send(
            "variables",
            {
                "variablesReference": int(variables_reference),
                "start": max(0, int(start)),
                "count": max(0, int(count)),
            },
        )

    def read_memory(
        self, memory_reference: str, *, offset: int = 0, count: int = 256
    ) -> dict[str, Any]:
        """只读内存（M18 / B3）：`readMemory` 请求，返回原始 body。

        **本层不解码、不落盘**：`bytes`（base64）与 `address` 原样交给上层，
        由端点响应回界面。解码与上限都在 `DebugManager`，这里只保证请求正确。
        """
        return self.send(
            "readMemory",
            {
                "memoryReference": str(memory_reference),
                "offset": int(offset),
                "count": max(1, int(count)),
            },
        )

    def resume(self, thread_id: int) -> dict[str, Any]:
        return self.send("continue", {"threadId": int(thread_id)})

    def next_step(self, thread_id: int) -> dict[str, Any]:
        return self.send("next", {"threadId": int(thread_id)})

    def step_in(self, thread_id: int) -> dict[str, Any]:
        return self.send("stepIn", {"threadId": int(thread_id)})

    def step_out(self, thread_id: int) -> dict[str, Any]:
        return self.send("stepOut", {"threadId": int(thread_id)})

    def pause(self, thread_id: int) -> dict[str, Any]:
        return self.send("pause", {"threadId": int(thread_id)})

    def evaluate(self, expression: str, frame_id: int = 0, *, context: str = "repl") -> dict[str, Any]:
        return self.send(
            "evaluate",
            {
                "expression": expression,
                "frameId": int(frame_id) if frame_id else None,
                "context": context,
            },
        )

    def disconnect(self, *, terminate_debuggee: bool = False) -> dict[str, Any]:
        return self.send(
            "disconnect",
            {"restart": False, "terminateDebuggee": bool(terminate_debuggee)},
            timeout=3.0,
        )

    def terminate(self) -> dict[str, Any]:
        return self.send("terminate", {}, timeout=3.0)

    # ------------------------------------------------------------------ 能力
    def supports(self, capability: str) -> bool:
        """某个 DAP 能力是否被适配器声明（B3：界面据此置灰控件）。"""
        return bool(self.capabilities.get(capability))


def _monotonic() -> float:
    import time

    return time.monotonic()


__all__ = ["DapClient", "DebugError", "normalize_event"]
