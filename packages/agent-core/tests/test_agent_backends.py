"""M34-A：可插拔发言后端（TurnRunner / CLI）。

覆盖：连接清单校验（白名单 / 超时 / 输出上限 / 坏文件）、CLI 子进程
（stdin 投递 / 非零退出 / 超时 / 输出上限）、档案 backend 字段兼容，
以及讨论引擎按档案选择后端且失败不弄挂整场。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

os.environ.setdefault("VIBE_MEMORY", "0")

from agent_core.agents.backends import (  # noqa: E402
    ALLOWED_COMMANDS,
    BackendConnection,
    BackendError,
    CliTurnRunner,
    allowed_commands_set,
    command_allowed,
    connections_path,
    load_connections,
    parse_allowed_commands,
    parse_connection,
    probe_connection,
    save_connections,
)
from agent_core.agents.discussion import DiscussionEngine  # noqa: E402
from agent_core.agents.profile import (  # noqa: E402
    AgentBackend,
    AgentProfile,
    AgentProfileError,
)
from agent_core.config import Config  # noqa: E402
from agent_core.host.server import HostServer  # noqa: E402
from agent_core.llm import ChatResponse  # noqa: E402

ECHO_SCRIPT = """
import sys
data = sys.stdin.read()
print("ECHO:" + data.replace("\\n", "|")[:120])
"""

SPEAKER_SCRIPT = """
import json, sys
sys.stdin.read()
payload = {
    "stance": "agree",
    "points": ["external backend agrees"],
    "claim": "external ok",
    "confidence": 0.8,
}
print("external speaker:")
print("```json")
print(json.dumps(payload, ensure_ascii=True))
print("```")
"""

FAIL_SCRIPT = """
import sys
sys.stdin.read()
print("boom", file=sys.stderr)
sys.exit(3)
"""

SLEEP_SCRIPT = """
import sys, time
sys.stdin.read()
time.sleep(10)
print("late")
"""

BIG_SCRIPT = """
import sys
sys.stdin.read()
print("x" * 5000)
"""

STREAM_SCRIPT = """
import sys, time
sys.stdin.read()
for i in range(3):
    print("line-%d" % i, flush=True)
    time.sleep(0.15)
"""

CODEX_JSONL_SCRIPT = """
import json, sys, time
sys.stdin.read()
events = [
    {"type": "thread.started", "thread_id": "t1"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": "第一段"}},
    {"type": "item.updated", "item": {"id": "i2", "type": "agent_message", "text": "第二"}},
    {"type": "item.completed", "item": {"id": "i2", "type": "agent_message", "text": "第二段"}},
    {"type": "turn.completed", "usage": {}},
]
for event in events:
    print(json.dumps(event, ensure_ascii=True), flush=True)
    time.sleep(0.02)
"""

PLAIN_FALLBACK_SCRIPT = """
import sys
sys.stdin.read()
print("plain-one")
print("plain-two")
"""

STOP_SCRIPT = """
import sys, time
sys.stdin.read()
print("A" * 600, flush=True)
time.sleep(5)
print("never", flush=True)
"""

IDLE_SCRIPT = """
import sys, time
sys.stdin.read()
print("first", flush=True)
time.sleep(5)
print("second", flush=True)
"""


class ScriptedClient:
    supports_native_tools = True

    def __init__(self, steps) -> None:
        self.steps = list(steps)
        self.calls = 0

    def chat(self, messages, tools=None, temperature=None):
        self.calls += 1
        if not self.steps:
            return ChatResponse(content="（剧本已空）")
        return ChatResponse(content=self.steps.pop(0))


class BackendHarness(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        (self.ws / ".vibe").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _script(self, name: str, body: str) -> Path:
        path = self.ws / name
        path.write_text(body, encoding="utf-8")
        return path

    def _connection(self, script: Path, **overrides) -> BackendConnection:
        raw = {
            "id": "fake",
            "kind": "cli",
            "command": sys.executable,
            "args": [str(script)],
            "timeout": 30,
        }
        raw.update(overrides)
        return parse_connection(raw, allowed_commands={"python"})


class ConnectionFileTests(BackendHarness):
    def test_missing_file_is_empty(self) -> None:
        self.assertEqual(load_connections(self.ws), {})

    def test_bad_json_is_an_error(self) -> None:
        connections_path(self.ws).write_text("{not json", encoding="utf-8")
        with self.assertRaises(BackendError):
            load_connections(self.ws)

    def test_command_allowlist(self) -> None:
        with self.assertRaises(BackendError) as ctx:
            parse_connection({"id": "x", "kind": "cli", "command": "bash"})
        self.assertIn("白名单", str(ctx.exception))

    def test_invalid_timeout_and_input(self) -> None:
        with self.assertRaises(BackendError):
            parse_connection(
                {"id": "x", "command": "codex", "timeout": 9999}
            )
        with self.assertRaises(BackendError):
            parse_connection({"id": "x", "command": "codex", "input": "argv"})

    def test_duplicate_ids_rejected(self) -> None:
        payload = {
            "version": 1,
            "backends": [
                {"id": "codex", "kind": "cli", "command": "codex"},
                {"id": "codex", "kind": "cli", "command": "codex"},
            ],
        }
        connections_path(self.ws).write_text(
            json.dumps(payload), encoding="utf-8"
        )
        with self.assertRaises(BackendError) as ctx:
            load_connections(self.ws)
        self.assertIn("重复", str(ctx.exception))

    def test_loads_codex_entry(self) -> None:
        payload = {
            "version": 1,
            "backends": [
                {
                    "id": "codex",
                    "kind": "cli",
                    "command": "codex",
                    "args": ["exec", "-"],
                }
            ],
        }
        connections_path(self.ws).write_text(
            json.dumps(payload), encoding="utf-8"
        )
        loaded = load_connections(self.ws)
        self.assertEqual(loaded["codex"].args, ("exec", "-"))


class CliRunnerTests(BackendHarness):
    def test_prompt_goes_through_stdin(self) -> None:
        conn = self._connection(self._script("echo.py", ECHO_SCRIPT))
        answer = CliTurnRunner(conn, workspace=self.ws).run(
            profile=AgentProfile(id="a", name="甲"),
            prompt="USER-ASK",
            system_prompt="SYS-RULES",
        )
        self.assertIn("SYS-RULES", answer)
        self.assertIn("USER-ASK", answer)

    def test_nonzero_exit_is_failure(self) -> None:
        conn = self._connection(self._script("fail.py", FAIL_SCRIPT))
        with self.assertRaises(BackendError) as ctx:
            CliTurnRunner(conn, workspace=self.ws).run(
                profile=AgentProfile(id="a", name="甲"), prompt="hi"
            )
        self.assertIn("退出码 3", str(ctx.exception))

    def test_timeout_kills_process(self) -> None:
        conn = self._connection(
            self._script("sleep.py", SLEEP_SCRIPT), timeout=1
        )
        with self.assertRaises(BackendError) as ctx:
            CliTurnRunner(conn, workspace=self.ws).run(
                profile=AgentProfile(id="a", name="甲"), prompt="hi"
            )
        self.assertIn("超时", str(ctx.exception))

    def test_output_limit(self) -> None:
        conn = self._connection(
            self._script("big.py", BIG_SCRIPT), maxOutputBytes=1024
        )
        with self.assertRaises(BackendError) as ctx:
            CliTurnRunner(conn, workspace=self.ws).run(
                profile=AgentProfile(id="a", name="甲"), prompt="hi"
            )
        self.assertIn("超过上限", str(ctx.exception))

    def test_missing_executable(self) -> None:
        conn = BackendConnection(
            id="ghost", kind="cli", command="codex-not-installed-xyz"
        )
        with self.assertRaises(BackendError):
            CliTurnRunner(conn, workspace=self.ws)


class StreamRunnerTests(BackendHarness):
    """M35-B：流式读取、Codex JSONL 解析、停止 / 空闲 / 输出上限。"""

    def _run(self, script: str, *, on_delta=None, should_stop=None, **overrides):
        conn = self._connection(self._script("s.py", script), stream=True, **overrides)
        return CliTurnRunner(conn, workspace=self.ws).run(
            profile=AgentProfile(id="a", name="甲"),
            prompt="hi",
            on_delta=on_delta,
            should_stop=should_stop,
        )

    def test_stream_delivers_multiple_deltas_that_join_to_answer(self) -> None:
        deltas: list[str] = []
        answer = self._run(STREAM_SCRIPT, on_delta=deltas.append)
        self.assertGreaterEqual(len(deltas), 2)
        self.assertEqual("".join(deltas).strip(), answer)
        self.assertEqual(answer, "line-0\nline-1\nline-2")

    def test_stream_answer_matches_whole_output_mode(self) -> None:
        whole = self._run(ECHO_SCRIPT)
        streamed = self._run(ECHO_SCRIPT, on_delta=lambda text: None)
        self.assertEqual(streamed, whole)

    def test_stream_without_subscriber_falls_back(self) -> None:
        self.assertEqual(self._run(ECHO_SCRIPT, on_delta=None), self._run(ECHO_SCRIPT))

    def test_codex_jsonl_is_parsed_and_updates_deduped(self) -> None:
        deltas: list[str] = []
        answer = self._run(CODEX_JSONL_SCRIPT, on_delta=deltas.append)
        self.assertEqual(answer, "第一段第二段")
        self.assertEqual("".join(deltas), answer)

    def test_unparsable_output_falls_back_to_whole_text(self) -> None:
        deltas: list[str] = []
        answer = self._run(PLAIN_FALLBACK_SCRIPT, on_delta=deltas.append)
        self.assertEqual(answer, "plain-one\nplain-two")
        self.assertEqual("".join(deltas).strip(), answer)

    def test_stop_terminates_and_keeps_partial_deltas(self) -> None:
        deltas: list[str] = []
        stopped = {"flag": False}

        def on_delta(text: str) -> None:
            deltas.append(text)
            stopped["flag"] = True

        with self.assertRaises(BackendError) as ctx:
            self._run(STOP_SCRIPT, on_delta=on_delta,
                      should_stop=lambda: stopped["flag"])
        self.assertIn("已停止", str(ctx.exception))
        self.assertTrue("".join(deltas).startswith("A" * 600))

    def test_idle_timeout(self) -> None:
        from unittest import mock

        from agent_core.agents import backends as module

        deltas: list[str] = []
        with mock.patch.object(module, "STREAM_IDLE_SECONDS", 0.5):
            with self.assertRaises(BackendError) as ctx:
                self._run(IDLE_SCRIPT, on_delta=deltas.append, timeout=30)
        self.assertIn("空闲超时", str(ctx.exception))
        self.assertIn("first", "".join(deltas))

    def test_stream_output_limit(self) -> None:
        with self.assertRaises(BackendError) as ctx:
            self._run(BIG_SCRIPT, on_delta=lambda text: None, maxOutputBytes=1024)
        self.assertIn("超过上限", str(ctx.exception))

    def test_stream_flag_round_trips_in_connection(self) -> None:
        conn = self._connection(self._script("s.py", ECHO_SCRIPT), stream=True)
        self.assertTrue(conn.stream)
        self.assertTrue(conn.to_dict()["stream"])
        self.assertFalse(self._connection(self._script("t.py", ECHO_SCRIPT)).stream)


class ProfileBackendTests(unittest.TestCase):
    def test_round_trip(self) -> None:
        profile = AgentProfile(
            id="a",
            name="甲",
            backend=AgentBackend(kind="cli", ref="codex"),
        )
        restored = AgentProfile.from_dict(profile.to_dict())
        self.assertEqual(restored.backend, AgentBackend("cli", "codex"))

    def test_old_profile_defaults_to_builtin(self) -> None:
        profile = AgentProfile.from_dict({"name": "乙"})
        self.assertIsNone(profile.backend)
        self.assertEqual(profile.to_dict()["backend"]["kind"], "builtin")

    def test_unknown_kind_rejected(self) -> None:
        with self.assertRaises(AgentProfileError):
            AgentProfile.from_dict(
                {"name": "丙", "backend": {"kind": "mcp", "ref": "x"}}
            )

    def test_cli_requires_ref(self) -> None:
        with self.assertRaises(AgentProfileError):
            AgentProfile.from_dict(
                {"name": "丁", "backend": {"kind": "cli", "ref": ""}}
            )


class DiscussionBackendTests(BackendHarness):
    def _config(self) -> Config:
        return Config.load(self.ws, multi_agent_enabled=True, audit_enabled=False)

    def _profiles(self, participant_backend: AgentBackend | None) -> list[AgentProfile]:
        return [
            AgentProfile(id="a", name="甲", role="架构师", system_prompt="你关注结构。"),
            AgentProfile(
                id="b",
                name="乙",
                role="外部",
                system_prompt="你关注风险。",
                tools=(),
                backend=participant_backend,
            ),
            AgentProfile(id="m", name="主持", role="会议主持人", system_prompt="保持中立。"),
        ]

    def _turn(self, stance: str, point: str) -> str:
        payload = {"stance": stance, "points": [point], "claim": point}
        return "```json\n" + json.dumps(payload) + "\n```"

    def test_cli_speaker_joins_discussion(self) -> None:
        script = self._script("speaker.py", SPEAKER_SCRIPT)
        conn = self._connection(script)
        client = ScriptedClient(
            [self._turn("agree", "builtin agrees"), "最终结论：一致。"]
        )
        engine = DiscussionEngine(
            self._config(),
            self._profiles(AgentBackend(kind="cli", ref="fake")),
            client,
            backends={"fake": conn},
        )
        discussion = engine.start(
            topic="选一个方案",
            participants=["a", "b"],
            moderator="m",
            max_rounds=1,
        )
        external = [
            turn for turn in discussion.turns if turn.agent_id == "b"
        ]
        self.assertEqual(len(external), 1)
        self.assertTrue(external[0].ok)
        self.assertEqual(external[0].stance, "agree")
        self.assertIn("external backend agrees", " ".join(external[0].points))

    def test_cli_stream_deltas_reach_discussion_events(self) -> None:
        script = self._script("speaker.py", SPEAKER_SCRIPT)
        conn = self._connection(script, stream=True)
        events: list[dict] = []
        engine = DiscussionEngine(
            self._config(),
            self._profiles(AgentBackend(kind="cli", ref="fake")),
            ScriptedClient([self._turn("agree", "builtin agrees"), "最终结论：一致。"]),
            backends={"fake": conn},
            on_event=events.append,
        )
        engine.start(
            topic="选一个方案",
            participants=["a", "b"],
            moderator="m",
            max_rounds=1,
        )
        deltas = [
            event for event in events
            if event.get("type") == "discussion.delta" and event.get("agentId") == "b"
        ]
        self.assertTrue(deltas)
        self.assertIn(
            "external speaker", "".join(str(event.get("text", "")) for event in deltas)
        )

    def test_missing_connection_fails_only_that_turn(self) -> None:
        client = ScriptedClient([self._turn("agree", "builtin agrees")])
        engine = DiscussionEngine(
            self._config(),
            self._profiles(AgentBackend(kind="cli", ref="missing")),
            client,
            backends={},
        )
        discussion = engine.start(
            topic="选一个方案",
            participants=["a", "b"],
            moderator="m",
            max_rounds=1,
        )
        external = [turn for turn in discussion.turns if turn.agent_id == "b"]
        self.assertEqual(len(external), 1)
        self.assertFalse(external[0].ok)
        self.assertIn("未找到 CLI 连接", external[0].error or "")


class AllowlistTests(unittest.TestCase):
    """M34-B：用户级白名单的解析与匹配。"""

    def test_comma_and_list_forms(self) -> None:
        self.assertEqual(parse_allowed_commands("codex, trae"), ("codex", "trae"))
        self.assertEqual(parse_allowed_commands(["Codex", "trae"]), ("codex", "trae"))

    def test_blank_falls_back_to_default(self) -> None:
        self.assertEqual(parse_allowed_commands(""), tuple(ALLOWED_COMMANDS))
        self.assertEqual(parse_allowed_commands([" "]), tuple(ALLOWED_COMMANDS))

    def test_invalid_entry_is_reported(self) -> None:
        with self.assertRaises(BackendError):
            parse_allowed_commands("codex;rm -rf /")

    def test_runtime_falls_back_instead_of_crashing(self) -> None:
        self.assertEqual(set(allowed_commands_set("!!!")), set(ALLOWED_COMMANDS))

    def test_stem_matching(self) -> None:
        self.assertTrue(command_allowed("codex", {"codex"}))
        self.assertFalse(command_allowed("bash", {"codex"}))
        if os.name == "nt":
            self.assertTrue(command_allowed("codex.CMD", {"codex"}))


class _PythonCommandMixin:
    @staticmethod
    def _python_allowed() -> set[str]:
        return {Path(sys.executable).stem.lower()}

    @staticmethod
    def _python_entry(conn_id: str = "py") -> dict:
        return {"id": conn_id, "kind": "cli", "command": sys.executable}


class SaveConnectionsTests(_PythonCommandMixin, BackendHarness):
    def test_save_then_load_roundtrip(self) -> None:
        saved = save_connections(
            self.ws, [self._python_entry()], allowed_commands=self._python_allowed()
        )
        self.assertIn("py", saved)
        raw = json.loads(connections_path(self.ws).read_text(encoding="utf-8"))
        self.assertEqual(raw["version"], 1)
        loaded = load_connections(self.ws, allowed_commands=self._python_allowed())
        self.assertEqual(loaded["py"].command, sys.executable)

    def test_invalid_entry_leaves_file_untouched(self) -> None:
        save_connections(
            self.ws, [self._python_entry()], allowed_commands=self._python_allowed()
        )
        before = connections_path(self.ws).read_text(encoding="utf-8")
        with self.assertRaises(BackendError):
            save_connections(
                self.ws,
                [self._python_entry(), {"id": "bad", "command": "bash"}],
                allowed_commands=self._python_allowed(),
            )
        self.assertEqual(connections_path(self.ws).read_text(encoding="utf-8"), before)

    def test_disallowed_command_is_rejected(self) -> None:
        with self.assertRaises(BackendError) as ctx:
            save_connections(
                self.ws, [self._python_entry()], allowed_commands={"codex"}
            )
        self.assertIn("白名单", str(ctx.exception))
        self.assertFalse(connections_path(self.ws).exists())

    def test_connection_count_limit(self) -> None:
        entries = [self._python_entry(f"c{index}") for index in range(21)]
        with self.assertRaises(BackendError) as ctx:
            save_connections(
                self.ws, entries, allowed_commands=self._python_allowed()
            )
        self.assertIn("最多", str(ctx.exception))


class ProbeTests(_PythonCommandMixin, BackendHarness):
    def test_probe_reports_version(self) -> None:
        conn = parse_connection(
            self._python_entry(), allowed_commands=self._python_allowed()
        )
        result = probe_connection(conn, workspace=self.ws)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["version"])
        self.assertEqual(result["login"], "unknown")

    def test_probe_missing_executable(self) -> None:
        conn = BackendConnection(
            id="ghost", kind="cli", command="codex-not-installed-xyz"
        )
        result = probe_connection(conn, workspace=self.ws)
        self.assertFalse(result["ok"])
        self.assertIn("未找到", result["detail"])


class BackendHttpTests(_PythonCommandMixin, unittest.TestCase):
    """M34-B：`/api/agent-backends` 的 GET / POST / POST test 真实 HTTP 面。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.ws = (root / "ws").resolve()
        self.ws.mkdir()
        self.host: HostServer | None = None
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        if self.host is not None:
            self.host.shutdown()
        self._tmp.cleanup()

    def _start(self, *, enabled: bool = True) -> None:
        allowed = ",".join(sorted(self._python_allowed() | {"codex"}))
        self.host = HostServer(
            Config.load(
                self.ws, multi_agent_enabled=enabled, agent_cli_allowed=allowed
            ),
            port=0,
            client=ScriptedClient([]),
        )
        self.host.start_background()
        self.base = f"http://127.0.0.1:{self.host.port}"
        self.token = self.host.guard.token

    def _request(self, method: str, path: str, body: dict | None = None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            self.base + path,
            data=data,
            headers={
                "Content-Type": "application/json",
                "X-Vibe-Token": self.token,
            },
            method=method,
        )
        try:
            with self._opener.open(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(raw or "{}")
            except json.JSONDecodeError:
                return exc.code, {"error": raw[:200]}

    def test_gate_off_returns_400(self) -> None:
        self._start(enabled=False)
        status, payload = self._request("GET", "/api/agent-backends")
        self.assertEqual(status, 400, payload)
        self.assertIn("VIBE_MULTI_AGENT", payload["error"])

    def test_list_save_and_probe(self) -> None:
        self._start()
        status, payload = self._request("GET", "/api/agent-backends")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["backends"], [])
        self.assertIn("agent-backends.json", payload["path"])
        self.assertIn(Path(sys.executable).stem.lower(), payload["allowedCommands"])

        status, payload = self._request(
            "POST", "/api/agent-backends", {"backends": [self._python_entry()]}
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["backends"][0]["allowed"])
        self.assertTrue(connections_path(self.ws).exists())

        status, payload = self._request(
            "POST",
            "/api/agent-backends",
            {"backends": [{"id": "bad", "command": "bash"}]},
        )
        self.assertEqual(status, 400, payload)
        self.assertIn("白名单", payload["error"])

        status, payload = self._request(
            "POST", "/api/agent-backends/test", {"id": "py"}
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["ok"], payload)
        self.assertTrue(payload["probe"]["version"])

        status, payload = self._request(
            "POST", "/api/agent-backends/test", {"id": "missing"}
        )
        self.assertEqual(status, 400, payload)


if __name__ == "__main__":
    unittest.main()
