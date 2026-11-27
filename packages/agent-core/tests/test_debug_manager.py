"""调试会话编排（M17 / C1–C3）—— 探测、单会话、上限、进程树、落盘与审计。

这一层不重复客户端的分帧细节，只钉住「编排纪律」：

- 探测表：没有适配器时给人话原因，**不抛异常**；显式覆盖优先。
- 单活动会话：第二次 `start` 明确拒绝，不静默换进程。
- 处处有上限：断点总数、调用栈深度、变量单次懒取条数。
- `stop` 收**两棵**进程树（适配器 + 被调试程序）。
- `debug.json` 是宿主资产：env **只落键名**，值绝不出现在工作区文件里。
- 审计只记 `session_id / adapter / action / reason / ms`，不含变量值。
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

from agent_core.debug import DebugManager  # noqa: E402
from agent_core.debug.adapters import probe_adapter  # noqa: E402
from agent_core.debug.client import DebugError  # noqa: E402
from tests.test_debug_client import process_alive, write_fake_adapter  # noqa: E402


class _Audit:
    def __init__(self) -> None:
        self.records: list[dict] = []

    def record(self, event: str, **fields) -> None:
        self.records.append({"event": event, **fields})


class DebugManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        self.script = write_fake_adapter(self.ws)
        self.log = self.ws / "dap.log"
        self.config_path = self.ws / ".vibe" / "debug.json"
        self.audit = _Audit()
        self.states: list[dict] = []
        self.outputs: list[dict] = []
        self._managers: list[DebugManager] = []

    def tearDown(self) -> None:
        for manager in self._managers:
            try:
                manager.stop("exit")
            except Exception:  # noqa: BLE001
                pass
        self._tmp.cleanup()

    # ---- 夹具 -------------------------------------------------------------
    def manager(self, mode: str = "normal", **options) -> DebugManager:
        manager = DebugManager(
            audit=self.audit,
            workspace=self.ws,
            config_path=options.pop("config_path", self.config_path),
            adapter_override=(
                f"{sys.executable} {self.script} {self.log} {mode}"
            ),
            timeout=options.pop("timeout", 5),
            max_breakpoints=options.pop("max_breakpoints", 100),
            watch_max=options.pop("watch_max", 20),
            memory_max_bytes=options.pop("memory_max_bytes", 4096),
            threads_max=options.pop("threads_max", 64),
            remote_enabled=options.pop("remote_enabled", False),
            remote_hosts=options.pop("remote_hosts", ()),
            on_state=self.states.append,
            on_output=self.outputs.append,
        )
        self._managers.append(manager)
        return manager

    def wait_state(self, state: str, timeout: float = 5.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            for item in reversed(self.states):
                if item.get("state") == state:
                    return item
            time.sleep(0.02)
        self.fail(f"等不到调试状态 {state}；已收到：{[s.get('state') for s in self.states]}")

    def log_records(self, kind: str) -> list[dict]:
        if not self.log.exists():
            return []
        rows = [
            json.loads(line)
            for line in self.log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        return [row for row in rows if row.get("kind") == kind]

    # ---- 探测表 -----------------------------------------------------------
    def test_probe_table_never_raises(self) -> None:
        empty = probe_adapter("")
        self.assertFalse(empty.available)
        self.assertTrue(empty.reason)

        node = probe_adapter("javascript")
        self.assertFalse(node.available)
        self.assertIn("Node", node.reason)

        unknown = probe_adapter("haskell")
        self.assertFalse(unknown.available)
        self.assertIn("没有登记", unknown.reason)

    def test_override_wins_and_records_binary_name_only(self) -> None:
        info = probe_adapter("python", f"{sys.executable} -m some.adapter")
        self.assertTrue(info.available)
        self.assertEqual(info.argv[0], sys.executable)
        self.assertEqual(info.argv[1:], ("-m", "some.adapter"))
        # 审计/界面只展示二进制名，不暴露完整本机路径
        self.assertEqual(info.command, Path(sys.executable).name)

    def test_adapters_snapshot_reports_override(self) -> None:
        manager = self.manager()
        payload = manager.adapters()
        self.assertTrue(payload["override"])
        languages = {item["language"] for item in payload["adapters"]}
        self.assertIn("python", languages)
        self.assertIn("cpp", languages)

    # ---- 单活动会话 --------------------------------------------------------
    def test_second_start_is_rejected(self) -> None:
        manager = self.manager("normal break")
        manager.start(program="app.py", language="python")
        with self.assertRaises(DebugError) as ctx:
            manager.start(program="app.py", language="python")
        self.assertIn("已有调试会话", str(ctx.exception))
        manager.stop("user")
        self.assertEqual(manager.state()["state"], "idle")
        self.assertFalse(manager.active)

    def test_attach_requires_port(self) -> None:
        manager = self.manager()
        with self.assertRaises(DebugError):
            manager.attach(port=0)

    # ---- M18：watch / 断点增强 / 内存 / 线程 / 寄存器 / 远程 ------------
    def test_watch_roundtrip_persists_expressions_only(self) -> None:
        manager = self.manager("normal break")
        manager.start(program="app.py", language="python")
        self.wait_state("stopped")
        manager.set_watch(["len(items)", "user.name"])
        self.assertEqual(
            manager.config_get()["watchExpressions"], ["len(items)", "user.name"]
        )
        results = manager.evaluate_watch(frame_id=11)["watchExpressions"]
        self.assertEqual([item["result"] for item in results], ["42", "42"])
        self.assertEqual(results[0]["expression"], "len(items)")

        raw = self.config_path.read_text(encoding="utf-8")
        self.assertIn("len(items)", raw)
        self.assertNotIn('"result"', raw, "watch 求值结果绝不落盘")
        # 新实例读回同一份表达式列表
        again = self.manager(config_path=self.config_path)
        self.assertEqual(
            again.config_get()["watchExpressions"], ["len(items)", "user.name"]
        )

    def test_watch_validation_and_single_failure(self) -> None:
        manager = self.manager("normal break", watch_max=2)
        with self.assertRaises(ValueError):
            manager.set_watch(["a", "b", "c"])
        with self.assertRaises(ValueError):
            manager.set_watch(["", "b"])
        with self.assertRaises(ValueError):
            manager.set_watch(["x" * 501])
        manager.start(program="app.py", language="python")
        self.wait_state("stopped")
        manager.set_watch(["ok_value", "bad_value"])
        results = manager.evaluate_watch(frame_id=11)["watchExpressions"]
        self.assertEqual(results[0]["result"], "42")
        self.assertTrue(results[1]["error"], "单条失败要如实标错")
        self.assertEqual(results[1]["result"], "")

    def test_breakpoint_enhanced_fields_roundtrip(self) -> None:
        manager = self.manager("normal break")
        manager.set_breakpoints(
            "app.py",
            [{"line": 7, "condition": "i > 0", "hitCondition": ">5",
              "logMessage": "i={i}"}],
        )
        payload = manager.config_get()["breakpoints"][0]
        self.assertEqual(payload["hitCondition"], ">5")
        self.assertEqual(payload["logMessage"], "i={i}")
        raw = self.config_path.read_text(encoding="utf-8")
        self.assertIn("hitCondition", raw)
        self.assertIn("i={i}", raw)
        with self.assertRaises(ValueError):
            manager.set_breakpoints("app.py", [{"line": 8, "hitCondition": ">x" * 51}])
        with self.assertRaises(ValueError):
            manager.config_put(
                {"breakpoints": [{"file": "a.py", "line": 1, "logMessage": "x" * 501}]}
            )

        # 运行时真正下发到适配器的字段也不能被吞（反向验证的钉子）。
        manager.start(program="app.py", language="python")
        self.wait_state("stopped")
        manager.set_breakpoints(
            "app.py",
            [{"line": 7, "hitCondition": ">5", "logMessage": "i={i}"}],
        )
        entries = self.log_records("breakpoints")[-1]["items"]
        self.assertEqual(entries[0]["hitCondition"], ">5")
        self.assertEqual(entries[0]["logMessage"], "i={i}")

    def test_memory_is_decoded_and_capped(self) -> None:
        manager = self.manager("normal break bigmemory", memory_max_bytes=4)
        manager.start(program="app.py", language="python")
        self.wait_state("stopped")
        result = manager.memory("0x1000", offset=0, count=999)
        # 下限 16：传 4 会被夹到 16，适配器返回 64 字节再按上限截断。
        self.assertEqual(result["hex"], bytes(range(16)).hex())
        self.assertEqual(result["bytes"], 16)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["address"], "0x1000")

    def test_memory_requires_adapter_capability(self) -> None:
        manager = self.manager("normal break nomem")
        manager.start(program="app.py", language="python")
        self.wait_state("stopped")
        with self.assertRaises(ValueError) as ctx:
            manager.memory("0x1000")
        self.assertIn("supportsReadMemoryRequest", str(ctx.exception))

    def test_threads_are_capped(self) -> None:
        manager = self.manager("normal break manythreads", threads_max=3)
        manager.start(program="app.py", language="python")
        self.wait_state("stopped")
        payload = manager.threads()
        self.assertEqual(len(payload["threads"]), 3)
        self.assertEqual(payload["total"], 100)
        self.assertTrue(payload["truncated"])
        self.assertEqual(payload["limit"], 3)
        self.assertEqual(manager.state()["threads"], 100)

    def test_register_scope_is_flagged_and_sorted_first(self) -> None:
        manager = self.manager("registers normal break")
        manager.start(program="app.py", language="python")
        self.wait_state("stopped")
        scopes = manager.scopes(11)["scopes"]
        self.assertEqual(scopes[0]["name"], "Registers")
        self.assertTrue(scopes[0]["isRegister"])
        self.assertFalse(scopes[1]["isRegister"])

    def test_remote_attach_policy(self) -> None:
        closed = self.manager()
        with self.assertRaises(DebugError) as ctx:
            closed.attach(port=1234, host="10.0.0.5")
        self.assertIn("VIBE_DEBUG_REMOTE", str(ctx.exception))

        allowed = self.manager(
            "normal break",
            remote_enabled=True,
            remote_hosts="10.0.0.5, build-01",
        )
        self.assertEqual(allowed.config_get()["remote"]["hosts"],
                         ["10.0.0.5", "build-01"])
        allowed.start(mode="attach", host="10.0.0.5", port=1234, language="python")
        self.wait_state("stopped")
        with self.assertRaises(DebugError) as ctx:
            allowed.attach(port=1234, host="10.0.0.6")
        self.assertIn("允许列表", str(ctx.exception))

        loopback = self.manager()
        loopback.attach(port=1234, host="localhost")
        self.wait_state("stopped")

    # ---- 上限 -------------------------------------------------------------
    def test_breakpoint_total_limit(self) -> None:
        manager = self.manager(max_breakpoints=2)
        manager.set_breakpoints("a.py", [{"line": 1}, {"line": 2}])
        with self.assertRaises(DebugError) as ctx:
            manager.set_breakpoints("b.py", [{"line": 3}])
        self.assertIn("上限", str(ctx.exception))

        with self.assertRaises(ValueError):
            manager.config_put(
                {"breakpoints": [{"file": "a.py", "line": n} for n in (1, 2, 3)]}
            )

    def test_variables_are_lazy_and_capped(self) -> None:
        manager = self.manager("normal break")
        manager.start(program="app.py", language="python")
        stopped = self.wait_state("stopped")
        self.assertEqual(stopped["threadId"], 1)

        scopes = manager.scopes(11)["scopes"]
        self.assertEqual([scope["name"] for scope in scopes], ["Locals", "Globals"])
        result = manager.variables(101, count=10000)
        self.assertEqual(result["limit"], 200)
        self.assertEqual(result["count"], 200)
        self.assertEqual(len(result["variables"]), 200)
        # 句柄保留：点开子项仍可按 variablesReference 懒取
        self.assertEqual(result["variables"][0]["variablesReference"], 103)

    def test_stack_depth_is_capped(self) -> None:
        manager = self.manager("normal break")
        manager.start(program="app.py", language="python")
        self.wait_state("stopped")
        payload = manager.stack(1, levels=999)
        self.assertEqual(len(payload["frames"]), 3)
        frame = payload["frames"][0]
        self.assertEqual((frame["name"], frame["line"]), ("main", 7))
        self.assertTrue(frame["file"].endswith("app.py"))

    # ---- 进程树回收 --------------------------------------------------------
    def test_stop_recycles_adapter_and_child_tree(self) -> None:
        manager = self.manager("normal break spawnchild")
        manager.start(program="app.py", language="python")
        self.wait_state("stopped")
        started = self.log_records("started")
        children = self.log_records("child")
        self.assertTrue(started and children)
        adapter_pid = int(started[0]["pid"])
        child_pid = int(children[0]["pid"])
        self.assertNotEqual(adapter_pid, os.getpid())
        self.assertTrue(process_alive(adapter_pid))

        manager.stop("user")
        deadline = time.time() + 5.0
        while time.time() < deadline and (
            process_alive(adapter_pid) or process_alive(child_pid)
        ):
            time.sleep(0.05)
        self.assertFalse(process_alive(adapter_pid), "适配器进程必须被回收")
        self.assertFalse(process_alive(child_pid), "被调试进程树必须被回收")
        self.assertEqual(manager.state()["state"], "idle")

    # ---- 落盘与审计 --------------------------------------------------------
    def test_debug_json_roundtrip_keeps_env_keys_only(self) -> None:
        os.environ["VIBE_TEST_SECRET_TOKEN"] = "super-secret-value"
        self.addCleanup(os.environ.pop, "VIBE_TEST_SECRET_TOKEN", None)
        manager = self.manager()
        manager.config_put(
            {
                "launchConfigs": [
                    {
                        "name": "调试 API",
                        "language": "python",
                        "program": "app.py",
                        "args": ["--serve"],
                        "cwd": "",
                        "envKeys": ["VIBE_TEST_SECRET_TOKEN"],
                        "mode": "launch",
                    }
                ],
                "breakpoints": [{"file": "app.py", "line": 5, "condition": "x > 1"}],
            }
        )
        raw = self.config_path.read_text(encoding="utf-8")
        self.assertIn("VIBE_TEST_SECRET_TOKEN", raw)
        self.assertNotIn("super-secret-value", raw, "环境变量的值绝不落盘")

        # 新实例读回同一份配置（断点与 launch 配置都不丢）
        again = self.manager(config_path=self.config_path)
        payload = again.config_get()
        self.assertEqual(payload["launchConfigs"][0]["name"], "调试 API")
        self.assertEqual(payload["launchConfigs"][0]["envKeys"], ["VIBE_TEST_SECRET_TOKEN"])
        self.assertEqual(payload["breakpoints"][0]["file"], "app.py")
        self.assertEqual(payload["breakpoints"][0]["line"], 5)

    def test_bad_debug_json_degrades_with_notice(self) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text("{not json", encoding="utf-8")
        manager = self.manager()
        payload = manager.state()
        self.assertTrue(payload["notice"])
        self.assertEqual(payload["breakpoints"], [])

    def test_audit_contains_metadata_only(self) -> None:
        manager = self.manager("normal break")
        manager.start(program="app.py", language="python")
        self.wait_state("stopped")
        manager.variables(101, count=5)
        manager.stop("user")

        blob = json.dumps(self.audit.records, ensure_ascii=False)
        self.assertNotIn("SECRET", blob, "变量值不进审计")
        self.assertNotIn("value-0", blob)
        self.assertNotIn("app.py", blob, "程序路径/正文不进审计")
        for record in self.audit.records:
            self.assertEqual(record["event"], "debug.session")
        actions = [record["action"] for record in self.audit.records]
        self.assertEqual(actions, ["launch", "stop"])
        stop = self.audit.records[-1]
        self.assertEqual(stop["reason"], "user")
        self.assertIsInstance(stop["ms"], int)

    def test_output_events_carry_text_but_never_audit(self) -> None:
        manager = self.manager("normal break")
        manager.start(program="app.py", language="python")
        self.wait_state("stopped")
        deadline = time.time() + 3.0
        while time.time() < deadline and not self.outputs:
            time.sleep(0.02)
        self.assertTrue(self.outputs)
        self.assertIn("程序输出第一行", self.outputs[0]["text"])
        blob = json.dumps(self.audit.records, ensure_ascii=False)
        self.assertNotIn("程序输出", blob)


if __name__ == "__main__":
    unittest.main()
