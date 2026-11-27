"""调试 / 扩展的宿主门面（M17 / C4–C6、D5）—— 门控、端点、事件、审计。

验收要点：

1. `VIBE_DEBUG` / `VIBE_EXTENSIONS` 默认关 → 门面 fail-closed、**不落任何资产**；
2. 打开态全链路：start → 断点 → 线程/栈/作用域/变量/求值 → stop；
3. `debug.state` 事件**只带元数据**，变量值不出现；
4. `debug.output` 可以带程序输出（只回本机界面），但审计里一个字符都没有；
5. 执行中的任务拒绝开始调试（`BusyError`），不抢正在跑的任务；
6. 端点与事件在 protocol / server 里登记齐全。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.config import Config  # noqa: E402
from agent_core.debug.model import (  # noqa: E402
    Breakpoint,
    Scope,
    Variable,
    WatchExpression,
)
from agent_core.host import protocol as P  # noqa: E402
from agent_core.host.session import BusyError, Session  # noqa: E402
from agent_core.llm import ChatResponse  # noqa: E402
from tests.test_debug_client import write_fake_adapter  # noqa: E402


class _FakeClient:
    supports_native_tools = True

    def chat(self, messages, tools=None, temperature=None):
        return ChatResponse(content="ok")


class _Harness(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        self.script = write_fake_adapter(self.ws)
        self.log = self.ws / "dap.log"
        self._sessions: list[Session] = []

    def tearDown(self) -> None:
        for sess in self._sessions:
            try:
                sess.close()
            except Exception:  # noqa: BLE001
                pass
        self._tmp.cleanup()

    def open(self, **overrides) -> Session:
        cfg = Config.load(self.ws, **overrides)
        sess = Session(cfg, client=_FakeClient())
        self._sessions.append(sess)
        return sess

    def debug_session(self) -> Session:
        return self.open(
            debug_enabled=True,
            debug_adapter=f"{sys.executable} {self.script} {self.log} normal break",
            debug_request_timeout=5,
        )

    def drain(self, sub, *, until=None, timeout: float = 6.0) -> list[dict]:
        out: list[dict] = []
        deadline = time.time() + timeout
        while time.time() < deadline:
            ev = sub.get(timeout=0.05)
            if ev is None:
                if until is not None and until(out):
                    break
                continue
            out.append(ev)
            if until is not None and until(out):
                break
        return out

    def audit_lines(self) -> list[dict]:
        path = self.ws / ".vibe" / "audit.jsonl"
        if not path.exists():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


class DisabledTests(_Harness):
    def test_debug_and_extensions_fail_closed_by_default(self) -> None:
        sess = self.open()
        with self.assertRaises(ValueError) as ctx:
            sess.debug_state()
        self.assertIn("VIBE_DEBUG", str(ctx.exception))
        with self.assertRaises(ValueError) as ctx:
            sess.extensions_list()
        self.assertIn("VIBE_EXTENSIONS", str(ctx.exception))

        # 未启用不落宿主资产
        self.assertFalse((self.ws / ".vibe" / "debug.json").exists())
        self.assertFalse((self.ws / ".vibe" / "extensions.json").exists())

    def test_protocol_registers_events_and_endpoints(self) -> None:
        self.assertEqual(P.DEBUG_STATE, "debug.state")
        self.assertEqual(P.DEBUG_OUTPUT, "debug.output")
        protocol_text = Path(P.__file__).read_text(encoding="utf-8")
        server_text = (Path(P.__file__).parent / "server.py").read_text(encoding="utf-8")
        self.assertIn("debug.state", protocol_text)
        self.assertIn("debug.output", protocol_text)
        for path in (
            "/api/debug",
            "/api/debug/state",
            "/api/debug/adapters",
            "/api/debug/start",
            "/api/debug/attach",
            "/api/debug/stop",
            "/api/debug/breakpoints",
            "/api/debug/action",
            "/api/debug/evaluate",
            "/api/debug/watch",
            "/api/debug/watch/evaluate",
            "/api/debug/memory",
            "/api/debug/config",
            "/api/debug/threads",
            "/api/debug/stack",
            "/api/debug/scopes",
            "/api/debug/variables",
            "/api/extensions",
            "/api/extensions/install",
            "/api/extensions/remove",
            "/api/extensions/toggle",
        ):
            self.assertIn(path, server_text)


class EnabledTests(_Harness):
    def test_full_debug_chain_endpoints_events_audit(self) -> None:
        sess = self.debug_session()
        state = sess.debug_state()
        self.assertTrue(state["enabled"])
        self.assertEqual(state["state"], "idle")
        self.assertIn("adapters", sess.debug_adapters())

        sub = sess.bus.subscribe()
        started = sess.debug_start(
            {"program": "app.py", "language": "python", "args": ["--serve"]}
        )
        self.assertIn(started["state"], ("running", "stopped", "launching"))
        session_id = started["sessionId"]
        self.assertEqual(len(session_id), 12)

        events = self.drain(
            sub,
            until=lambda items: any(
                item.get("type") == P.DEBUG_STATE and item.get("state") == "stopped"
                for item in items
            ),
        )
        stopped = [
            item
            for item in events
            if item.get("type") == P.DEBUG_STATE and item.get("state") == "stopped"
        ]
        self.assertTrue(stopped, events)
        self.assertEqual(stopped[-1]["threadId"], 1)

        bps = sess.debug_set_breakpoints(
            {
                "file": "app.py",
                "breakpoints": [
                    {"line": 3, "condition": "x > 0", "hitCondition": ">2",
                     "logMessage": "x={x}"}
                ],
            }
        )
        self.assertEqual(bps["breakpoints"][0]["line"], 3)
        self.assertEqual(bps["breakpoints"][0]["hitCondition"], ">2")
        self.assertEqual(bps["breakpoints"][0]["logMessage"], "x={x}")

        threads = sess.debug_threads()
        self.assertEqual(threads["threads"][0]["id"], 1)
        stack = sess.debug_stack(1)
        frame_id = stack["frames"][0]["id"]
        scopes = sess.debug_scopes(frame_id)
        locals_ref = scopes["scopes"][0]["variablesReference"]
        variables = sess.debug_variables(locals_ref, count=5)
        # 变量值是会话内数据：端点响应**可以**带（只回本机界面）
        self.assertIn("SECRET", json.dumps(variables, ensure_ascii=False))
        evaluated = sess.debug_evaluate({"expression": "1 + 1", "frameId": frame_id})
        self.assertEqual(evaluated["result"], "42")

        # M18：watch 只落表达式；结果只在端点响应
        watch = sess.debug_set_watch(
            {"expressions": ["len(items)", "bad_value"]}
        )
        self.assertEqual(watch["watchExpressions"], ["len(items)", "bad_value"])
        watch_results = sess.debug_evaluate_watch({"frameId": frame_id})
        self.assertEqual(len(watch_results["watchExpressions"]), 2)
        self.assertEqual(watch_results["watchExpressions"][0]["result"], "42")
        self.assertTrue(watch_results["watchExpressions"][1]["error"])

        # M18：只读内存 hex 只在端点响应
        memory = sess.debug_memory("0x1000", 0, 4)
        self.assertEqual(memory["bytes"], 4)
        self.assertEqual(len(memory["hex"]), 8)
        self.assertTrue(sess.debug_state()["watchExpressions"])
        self.assertFalse(sess.debug_state()["remote"]["enabled"])

        sess.debug_action({"action": "continue", "threadId": 1})
        sess.debug_stop()
        self.assertEqual(sess.debug_state()["state"], "idle")

        # ---- 事件：state 只带元数据；output 可带正文 --------------------
        evs = events + self.drain(sub, timeout=0.4)
        state_payloads = [item for item in evs if item.get("type") == P.DEBUG_STATE]
        self.assertTrue(state_payloads)
        blob = json.dumps(state_payloads, ensure_ascii=False)
        self.assertNotIn("SECRET", blob)
        self.assertNotIn("value-0", blob)
        for item in state_payloads:
            self.assertNotIn("value", item)
            self.assertNotIn("source", item)
            # M18：watch 结果 / 内存 hex 也不许顺着事件流出
            self.assertNotIn("hex", item)
            self.assertNotIn("result", item)
        outputs = [item for item in evs if item.get("type") == P.DEBUG_OUTPUT]
        self.assertTrue(any("程序输出第一行" in item.get("text", "") for item in outputs))

        # ---- 审计：只有 debug.session，元数据，无变量/路径/输出 ---------
        records = [row for row in self.audit_lines() if row.get("event") == "debug.session"]
        self.assertEqual([row["action"] for row in records], ["launch", "stop"])
        self.assertEqual(records[-1]["reason"], "user")
        audit_blob = json.dumps(records, ensure_ascii=False)
        self.assertNotIn("SECRET", audit_blob)
        self.assertNotIn("app.py", audit_blob)
        self.assertNotIn("程序输出", audit_blob)
        for row in records:
            for key in ("session_id", "adapter", "action", "reason", "ms"):
                self.assertIn(key, row)
            # 除审计信封字段外，不夹带任何调试正文
            for key in row:
                self.assertIn(
                    key,
                    {
                        "event", "session_id", "adapter", "action", "reason", "ms",
                        "ts", "seq", "prev", "hash", "pid", "session",
                    },
                )

    def test_debug_json_is_written_by_host(self) -> None:
        sess = self.debug_session()
        sess.debug_config_put(
            {
                "launchConfigs": [
                    {
                        "name": "API",
                        "language": "python",
                        "program": "app.py",
                        "args": [],
                        "cwd": "",
                        "envKeys": [],
                        "mode": "launch",
                    }
                ],
                "breakpoints": [{"file": "app.py", "line": 2}],
            }
        )
        sess.debug_set_watch({"expressions": ["len(items)"]})
        path = self.ws / ".vibe" / "debug.json"
        self.assertTrue(path.exists())
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["launchConfigs"][0]["name"], "API")
        self.assertEqual(payload["watchExpressions"], ["len(items)"])
        self.assertEqual(sess.debug_config_get()["breakpoints"][0]["line"], 2)

    def test_busy_run_rejects_debug_start(self) -> None:
        sess = self.debug_session()
        sess._state = P.STATE_RUNNING  # 模拟任务执行中
        with self.assertRaises(BusyError):
            sess.debug_start({"program": "app.py", "language": "python"})

    def test_extensions_facade_lists_builtin_catalog(self) -> None:
        sess = self.open(extensions_enabled=True)
        payload = sess.extensions_list()
        self.assertIn("catalog", payload)
        self.assertTrue(payload["catalog"])
        self.assertIn("mcpEnabled", payload)


class ModelTests(unittest.TestCase):
    """M18 / A2：会话内数据只走 `to_api()`，`describe()` 一律不带。"""

    def test_watch_and_variable_hide_session_data(self) -> None:
        watch = WatchExpression("x", result="SECRET", type="str")
        self.assertEqual(watch.describe(), {"expression": "x"})
        self.assertEqual(watch.to_api()["result"], "SECRET")

        variable = Variable("v", value="SECRET", type="str", memory_reference="0x1")
        self.assertNotIn("value", variable.describe())
        self.assertNotIn("memoryReference", variable.describe())
        self.assertEqual(variable.to_api()["memoryReference"], "0x1")

        scope = Scope("Registers", 1, is_register=True)
        self.assertTrue(scope.describe()["isRegister"])

        bp = Breakpoint("a.py", 1, hit_condition=">5", log_message="x={x}")
        self.assertEqual(bp.describe()["hitCondition"], ">5")
        self.assertEqual(bp.describe()["logMessage"], "x={x}")


class ConfigTests(_Harness):
    def test_debug_enhancement_defaults_and_env_clamps(self) -> None:
        cfg = Config.load(self.ws)
        self.assertEqual(cfg.debug_watch_max, 20)
        self.assertEqual(cfg.debug_memory_max_bytes, 4096)
        self.assertEqual(cfg.debug_threads_max, 64)
        self.assertFalse(cfg.debug_remote_enabled)
        self.assertEqual(cfg.debug_remote_hosts, "")

        env = {
            "VIBE_DEBUG_WATCH_MAX": "0",
            "VIBE_DEBUG_MEMORY_MAX": "1",
            "VIBE_DEBUG_THREADS_MAX": "0",
            "VIBE_DEBUG_REMOTE": "1",
            "VIBE_DEBUG_REMOTE_HOSTS": "build-01, 10.0.0.5",
        }
        for key, value in env.items():
            os.environ[key] = value
            self.addCleanup(os.environ.pop, key, None)
        cfg = Config.load(self.ws)
        self.assertEqual(cfg.debug_watch_max, 1)          # 下限 1
        self.assertEqual(cfg.debug_memory_max_bytes, 16)  # 下限 16
        self.assertEqual(cfg.debug_threads_max, 1)        # 下限 1
        self.assertTrue(cfg.debug_remote_enabled)
        self.assertEqual(cfg.debug_remote_hosts, "build-01, 10.0.0.5")

        os.environ["VIBE_DEBUG_MEMORY_MAX"] = "999999"
        self.assertEqual(Config.load(self.ws).debug_memory_max_bytes, 65536)


class RemoteAttachTests(_Harness):
    """M18 / ADR-047：远程 attach 默认关，非回环需两道闸。"""

    def test_remote_attach_rejected_by_default(self) -> None:
        sess = self.debug_session()
        with self.assertRaises(ValueError) as ctx:
            sess.debug_attach({"host": "10.1.2.3", "port": 9229})
        self.assertIn("VIBE_DEBUG_REMOTE", str(ctx.exception))

    def test_remote_attach_requires_allowlist(self) -> None:
        sess = self.open(
            debug_enabled=True,
            debug_adapter=f"{sys.executable} {self.script} {self.log} normal break",
            debug_request_timeout=5,
            debug_remote_enabled=True,
            debug_remote_hosts="build-01",
        )
        with self.assertRaises(ValueError) as ctx:
            sess.debug_attach({"host": "10.1.2.3", "port": 9229})
        self.assertIn("允许列表", str(ctx.exception))

    def test_remote_attach_allowed_by_allowlist(self) -> None:
        sess = self.open(
            debug_enabled=True,
            debug_adapter=f"{sys.executable} {self.script} {self.log} normal break",
            debug_request_timeout=5,
            debug_remote_enabled=True,
            debug_remote_hosts="10.1.2.3",
        )
        state = sess.debug_attach({"host": "10.1.2.3", "port": 9229})
        self.assertEqual(state["mode"], "attach")
        self.assertTrue(sess.debug_state()["remote"]["enabled"])
        sess.debug_stop()


if __name__ == "__main__":
    unittest.main()
