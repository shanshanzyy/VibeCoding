"""DAP 客户端（M17 / B1–B4）—— 分帧、配对、超时、崩溃、关闭无残留。

这一层的四个静默错都会「看起来正常、实际出错」：

1. **按行读**：DAP 正文是 JSON，但适配器完全可以（也常常）发**带缩进/换行**
   的帧。按行读只会拿到第一行，然后 `json.loads` 失败 —— 症状是「偶发解析
   失败」。这里让假适配器把整帧 `indent=2` 发出来，把「按 `Content-Length`
   字节数读满」钉死。
2. **读写耦合**：适配器会先推 `stopped` 事件、后回 `launch` 响应。请求侧若
   边等边读，就会把事件当垃圾丢掉或直接死锁。
3. **假成功**：超时返回空结果会让界面显示「已继续」但其实没继续。
4. **孤儿进程**：`close()` 之后适配器必须真的退出。

假适配器是一个纯 stdlib 的 Python 子进程（`sys.executable`），因此**任何装了
Python 的机器都能跑**，不依赖 debugpy。
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.debug.client import DapClient, DebugError, normalize_event  # noqa: E402

# --------------------------------------------------------------------------- 假 DAP 适配器
# 用 `sys.executable 本脚本 LOG MODE` 启动；每收一条请求写一行日志，
# 于是「客户端到底发了什么」与「进程何时退出」都能被断言。
FAKE_DAP = r'''
import json, os, subprocess, sys, time

LOG = sys.argv[1]
MODE = " ".join(sys.argv[2:]) if len(sys.argv) > 2 else "normal"
_seq = 0
_child = None


def next_seq():
    global _seq
    _seq += 1
    return _seq


def log(kind, **extra):
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"kind": kind, **extra}, ensure_ascii=False) + "\n")


def send(message):
    body = json.dumps(message, ensure_ascii=False,
                      indent=(2 if "pretty" in MODE else None)).encode("utf-8")
    sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
    sys.stdout.buffer.flush()


def respond(req, body=None, success=True, message=""):
    msg = {
        "seq": next_seq(),
        "type": "response",
        "request_seq": int(req.get("seq") or 0),
        "command": str(req.get("command") or ""),
        "success": bool(success),
    }
    if success:
        msg["body"] = body or {}
    else:
        msg["message"] = message
    send(msg)


def event(name, body=None):
    send({"seq": next_seq(), "type": "event", "event": name, "body": body or {}})


def read_exactly(stream, size):
    chunks = []
    while size > 0:
        chunk = stream.read(size)
        if not chunk:
            return None
        chunks.append(chunk)
        size -= len(chunk)
    return b"".join(chunks)


def read_message():
    length = -1
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        key, _, value = line.decode("ascii", "replace").partition(":")
        if key.strip().lower() == "content-length":
            length = int(value.strip())
    if length <= 0:
        return None
    body = read_exactly(sys.stdin.buffer, length)
    if body is None:
        return None
    return json.loads(body.decode("utf-8"))


if MODE.startswith("crash-now"):
    os._exit(3)

if "spawnchild" in MODE:
    _child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    log("child", pid=_child.pid)

log("started", pid=os.getpid())

while True:
    req = read_message()
    if req is None:
        break
    cmd = str(req.get("command") or "")
    log("command", command=cmd)
    if cmd == "initialize":
        caps = {
            "supportsConfigurationDoneRequest": True,
            "supportsConditionalBreakpoints": True,
            "supportsHitConditionalBreakpoints": True,
            "supportsLogPoints": True,
            "supportsEvaluateForHovers": True,
            "supportsVariablePaging": True,
            "supportsMemoryReferences": True,
        }
        if "nomem" not in MODE:
            caps["supportsReadMemoryRequest"] = True
        respond(req, caps)
        event("initialized")
    elif cmd == "setBreakpoints":
        items = (req.get("arguments") or {}).get("breakpoints") or []
        log("breakpoints", items=items)
        respond(req, {"breakpoints": [
            {"verified": True, "line": int(item.get("line") or 0)} for item in items
        ]})
    elif cmd in ("configurationDone", "setExceptionBreakpoints"):
        respond(req, {})
    elif cmd == "threads":
        args = req.get("arguments") or {}
        log("threads", args=args)
        if "manythreads" in MODE:
            respond(req, {"threads": [
                {"id": index + 1, "name": "worker%d" % index} for index in range(100)
            ]})
        else:
            respond(req, {"threads": [{"id": 1, "name": "main"}]})
    elif cmd in ("launch", "attach"):
        if "hang-launch" in MODE:
            continue
        if MODE.startswith("crash-launch"):
            os._exit(3)
        if "eventfirst" in MODE:
            event("stopped", {"reason": "entry", "threadId": 1, "allThreadsStopped": True})
            respond(req, {})
        else:
            respond(req, {})
            if "break" in MODE:
                time.sleep(0.05)
                event("output", {"category": "stdout",
                                 "text": "程序输出第一行\n程序输出第二行"})
                event("stopped", {"reason": "breakpoint", "threadId": 1,
                                  "hitBreakpointIds": [1], "allThreadsStopped": True})
    elif cmd == "stackTrace":
        frames = []
        for index in range(3):
            frames.append({
                "id": 11 + index,
                "name": "main" if index == 0 else "call%d" % index,
                "source": {"path": os.path.join(os.path.dirname(LOG), "app.py")},
                "line": 7 + index,
                "column": 3,
            })
        respond(req, {"stackFrames": frames})
    elif cmd == "scopes":
        scopes = [
            {"name": "Locals", "variablesReference": 101, "expensive": False},
            {"name": "Globals", "variablesReference": 102, "expensive": True},
        ]
        if "registers" in MODE:
            scopes.insert(1, {"name": "Registers", "variablesReference": 104,
                              "expensive": False})
        respond(req, {"scopes": scopes})
    elif cmd == "variables":
        args = req.get("arguments") or {}
        ref = int(args.get("variablesReference") or 0)
        start = int(args.get("start") or 0)
        count = int(args.get("count") or 0)
        log("variables", args={"reference": ref, "start": start, "count": count})
        total = 500 if ref == 101 else 3
        stop = min(total, start + max(0, count))
        items = []
        for index in range(start, stop):
            items.append({
                "name": "var%d" % index,
                "value": "value-%d-SECRET" % index,
                "type": "str",
                "variablesReference": 103 if index == 0 else 0,
            })
        respond(req, {"variables": items})
    elif cmd == "evaluate":
        args = req.get("arguments") or {}
        log("evaluate", args=args)
        expression = str(args.get("expression") or "")
        if "bad" in expression:
            respond(req, {}, success=False, message="名称未定义")
        else:
            respond(req, {"result": "42", "type": "int", "variablesReference": 0})
    elif cmd == "readMemory":
        import base64
        args = req.get("arguments") or {}
        log("readMemory", args=args)
        if "bigmemory" in MODE:
            raw = bytes(range(64))
        else:
            offset = int(args.get("offset") or 0)
            count = max(0, int(args.get("count") or 0))
            raw = bytes(((offset + index) % 256) for index in range(count))
        respond(req, {
            "address": str(args.get("memoryReference") or ""),
            "data": base64.b64encode(raw).decode("ascii"),
        })
    elif cmd == "continue":
        respond(req, {"allThreadsContinued": True})
        event("continued", {"threadId": 1, "allThreadsContinued": True})
    elif cmd == "echo":
        respond(req, {"echo": (req.get("arguments") or {}).get("text")})
    elif cmd == "hang":
        continue
    elif cmd in ("disconnect", "terminate"):
        # **不要退出**：让 manager 的进程树回收真正去收这棵树。
        respond(req, {})
    else:
        respond(req, {}, success=False, message="unsupported")

log("exit")
'''


def write_fake_adapter(directory: Path) -> Path:
    """把假适配器脚本写进临时目录并返回路径。"""
    script = Path(directory) / "fake_dap.py"
    script.write_text(FAKE_DAP, encoding="utf-8", newline="")
    return script


def process_alive(pid: int) -> bool:
    """跨平台判断进程是否还在（不引入 psutil）。"""
    if not pid:
        return False
    if os.name == "nt":
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            return False
        return str(pid) in (out.stdout or "")
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class DapClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        self.script = write_fake_adapter(self.ws)
        self.log = self.ws / "dap.log"
        self._clients: list[DapClient] = []

    def tearDown(self) -> None:
        for client in self._clients:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
        self._tmp.cleanup()

    def client(self, mode: str = "normal", *, timeout: float = 5.0) -> DapClient:
        client = DapClient(
            (sys.executable, str(self.script), str(self.log), mode),
            self.ws,
            name="fake-dap",
            timeout=timeout,
        )
        client.start()
        self._clients.append(client)
        return client

    # ---- 分帧 -------------------------------------------------------------
    def test_multiline_frame_is_read_as_whole(self) -> None:
        """帧体带缩进/换行时，必须按 `Content-Length` 字节数读满。"""
        client = self.client("pretty")
        text = "第一行\n第二行\n中文换行"
        result = client.send("echo", {"text": text})
        self.assertEqual(result["echo"], text)

    def test_event_before_response_does_not_deadlock(self) -> None:
        """适配器先推 `stopped`、后回 `launch` 响应时请求不死锁。"""
        client = self.client("eventfirst")
        result = client.send("launch", {"program": "app.py"}, timeout=3.0)
        self.assertIsInstance(result, dict)
        stopped = client.wait_event("stopped", timeout=3.0)
        self.assertEqual(stopped["threadId"], 1)
        self.assertEqual(stopped["reason"], "entry")

    # ---- M18：能力协商 / 断点增强 / 内存 --------------------------------
    def test_initialize_advertises_paging_and_memory(self) -> None:
        """M18 真的实现了分页与只读内存，initialize 必须如实声明。"""
        client = self.client("normal")
        self.assertTrue(client.supports("supportsVariablePaging"))
        self.assertTrue(client.supports("supportsMemoryReferences"))

    def test_set_breakpoints_passes_enhanced_fields(self) -> None:
        """hitCondition / logMessage 透传；空串不下发（防被当成恒不命中）。"""
        client = self.client("normal")
        client.set_breakpoints(
            "app.py",
            [
                {"line": 3, "condition": "i > 0", "hitCondition": ">5",
                 "logMessage": "x={x}"},
                {"line": 4, "condition": "", "hitCondition": "", "logMessage": ""},
            ],
        )
        rows = [
            json.loads(line)
            for line in self.log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        entries = [row for row in rows if row.get("kind") == "breakpoints"][-1]["items"]
        self.assertEqual(entries[0]["hitCondition"], ">5")
        self.assertEqual(entries[0]["logMessage"], "x={x}")
        self.assertNotIn("condition", entries[1])
        self.assertNotIn("hitCondition", entries[1])
        self.assertNotIn("logMessage", entries[1])

    def test_read_memory_returns_raw_body(self) -> None:
        """readMemory 只发请求、回原始 body；本层不解码。"""
        client = self.client("normal")
        body = client.read_memory("0x1000", offset=2, count=4)
        expected = bytes(((2 + index) % 256) for index in range(4))
        self.assertEqual(body["data"], base64.b64encode(expected).decode("ascii"))
        rows = [
            json.loads(line)
            for line in self.log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        args = [row for row in rows if row.get("kind") == "readMemory"][-1]["args"]
        self.assertEqual(args["memoryReference"], "0x1000")
        self.assertEqual(args["offset"], 2)
        self.assertEqual(args["count"], 4)

    def test_thread_event_is_normalized(self) -> None:
        thread = normalize_event("thread", {"reason": "started", "threadId": 7})
        self.assertEqual(
            (thread["kind"], thread["reason"], thread["threadId"]),
            ("thread", "started", 7),
        )
        # `memory` 事件本轮不消费：不归一化，避免多一条无主数据。
        memory = normalize_event("memory", {"memoryReference": "0x1"})
        self.assertEqual(memory, {"kind": "memory"})

    # ---- 超时 / 崩溃 -------------------------------------------------------
    def test_request_timeout_raises_instead_of_empty_result(self) -> None:
        client = self.client("normal", timeout=0.3)
        started = time.monotonic()
        with self.assertRaises(DebugError) as ctx:
            client.send("hang")
        self.assertIn("没有响应", str(ctx.exception))
        self.assertLess(time.monotonic() - started, 3.0)

    def test_adapter_crash_marks_failure_and_fails_fast(self) -> None:
        client = DapClient(
            (sys.executable, str(self.script), str(self.log), "crash-launch"),
            self.ws,
            name="fake-dap",
            timeout=0.5,
        )
        self._clients.append(client)
        client.start()
        with self.assertRaises(DebugError):
            client.send("launch", {"program": "app.py"}, timeout=2.0)
        self.assertTrue(client.failure)
        # 进程已死：后续请求必须立刻失败，而不是再挂一个完整超时。
        started = time.monotonic()
        with self.assertRaises(DebugError):
            client.send("threads")
        self.assertLess(time.monotonic() - started, 1.0)

    def test_adapter_dead_on_start_raises(self) -> None:
        client = DapClient(
            (sys.executable, str(self.script), str(self.log), "crash-now"),
            self.ws,
            name="fake-dap",
            timeout=0.5,
        )
        self._clients.append(client)
        with self.assertRaises(DebugError):
            client.start()

    # ---- 关闭无残留 --------------------------------------------------------
    def test_close_leaves_no_child_process(self) -> None:
        client = self.client("normal")
        pid = client.pid
        self.assertTrue(pid)
        self.assertTrue(process_alive(pid))
        client.close()
        deadline = time.time() + 3.0
        while time.time() < deadline and process_alive(pid):
            time.sleep(0.05)
        self.assertFalse(process_alive(pid), "close() 后适配器进程必须退出")
        self.assertTrue(client.closed)

    def test_close_is_idempotent(self) -> None:
        client = self.client("normal")
        client.close()
        client.close()  # 不抛、不重复收尸

    # ---- 事件归一化 --------------------------------------------------------
    def test_normalize_event_shapes(self) -> None:
        stopped = normalize_event(
            "stopped", {"reason": "breakpoint", "threadId": 3, "hitBreakpointIds": [1, 2]}
        )
        self.assertEqual(stopped["state"], "stopped")
        self.assertEqual(stopped["threadId"], 3)
        self.assertEqual(stopped["hitBreakpointIds"], [1, 2])

        output = normalize_event("output", {"category": "stderr", "text": "坏消息\n第二行"})
        self.assertEqual(output["category"], "stderr")
        self.assertEqual(output["chars"], len("坏消息\n第二行"))

        self.assertEqual(normalize_event("exited", {"exitCode": 2})["exitCode"], 2)
        self.assertTrue(normalize_event("terminated", {})["terminated"])
        self.assertFalse(normalize_event("continued", {"threadId": 1})["allThreadsContinued"])
        bp = normalize_event(
            "breakpoint",
            {"reason": "changed", "breakpoint": {"source": {"path": "/w/a.py"}, "line": 9, "verified": True}},
        )
        self.assertEqual((bp["file"], bp["line"], bp["verified"]), ("/w/a.py", 9, True))
        self.assertEqual(normalize_event("custom", {})["kind"], "custom")


if __name__ == "__main__":
    unittest.main()
