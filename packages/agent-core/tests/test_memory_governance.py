"""记忆治理（M35-E4）测试。

覆盖计划中列出的五条：

1. 更新文本 / 标签 / 作用域走同一套校验，非法作用域明确拒绝；
2. `list_memories(scope=...)` 按作用域过滤，默认仍是全量；
3. 删除即时生效（同步提交，下一次读取就看不到），重复删除 `removed:false`；
4. 自动写入开关：环境变量优先，界面写入落 `settings.json`；
5. `memory_auto_write=false` 时工具面没有 `remember`，默认态与改造前一致。

审计只记元数据（ADR-006）：文本正文不得出现在审计行里。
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.config import Config  # noqa: E402
from agent_core.host.server import HostServer  # noqa: E402
from agent_core.llm import ChatResponse  # noqa: E402
from agent_core.loop import Agent  # noqa: E402
from tests.test_agent_loop import FakeClient  # noqa: E402

REMEMBER = "remember"


class _Client:
    """宿主构造用：本文件不触发模型调用。"""

    def complete(self, prefix, suffix="", max_tokens=None, fim=True):
        return "", "fim"

    def chat(self, messages, tools=None, temperature=None):
        return ChatResponse(content="ok")


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        self._env = {
            key: os.environ.get(key)
            for key in (
                "VIBE_SETTINGS",
                "VIBE_MEMORY_AUTO_WRITE",
                "VIBE_MEMORY_GLOBAL",
                "VIBE_MEMORY_PROJECT",
            )
        }
        # settings.json 指到临时目录：界面写开关不能污染开发机的真实设置。
        os.environ["VIBE_SETTINGS"] = str(self.ws / "settings.json")
        os.environ.pop("VIBE_MEMORY_AUTO_WRITE", None)
        os.environ.pop("VIBE_MEMORY_GLOBAL", None)
        os.environ.pop("VIBE_MEMORY_PROJECT", None)
        self.host = HostServer(self._config(), port=0, client=_Client())
        self.host.start_background()
        self.session = self.host.ctx.session
        self.base = f"http://127.0.0.1:{self.host.port}"
        self.token = self.host.guard.token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        # HostServer 不拥有 Session：记忆库连接必须由这里显式关掉（Windows 下
        # 未关闭的 sqlite 会锁住库文件，临时目录清理会报 PermissionError）。
        self.session.close()
        self.host.shutdown()
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def _config(self, **overrides) -> Config:
        options = {
            "memory_enabled": True,
            "memory_db": str(self.ws / "mem.db"),
        }
        options.update(overrides)
        return Config.load(self.ws, **options)

    # ---- HTTP ---------------------------------------------------------------
    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        request.add_header("X-Vibe-Token", self.token)
        with self.opener.open(request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))

    def _status(self, method: str, path: str, body: dict | None = None) -> int:
        try:
            self._request(method, path, body)
        except urllib.error.HTTPError as exc:
            try:
                exc.read()
            finally:
                exc.close()
            return exc.code
        return 200

    def _events(self, name: str) -> list[dict]:
        path = self.session.agent.config.audit_path
        if not path.exists():
            return []
        out: list[dict] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            if entry.get("event") == name:
                out.append(entry)
        return out


class UpdateTests(_Base):
    def test_update_text_tags_and_scope(self) -> None:
        added = self.session.add_memory("原始内容", ["a"])
        mem_id = added["item"]["id"]

        result = self.session.update_memory(
            mem_id, text="改后内容", tags=["b", "c"], scope="agent"
        )
        self.assertTrue(result["ok"])
        item = result["item"]
        self.assertEqual(item["text"], "改后内容")
        self.assertEqual(item["tags"], ["b", "c"])
        self.assertEqual(item["scope"], "agent")

        listed = self.session.list_memories("agent")
        self.assertEqual([row["id"] for row in listed["items"]], [mem_id])
        self.assertEqual(listed["scopes"], ["user", "agent", "project"])
        self.assertEqual(listed["scope"], "agent")

        events = self._events("memory.update")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["scope"], "agent")
        self.assertEqual(events[0]["chars"], len("改后内容"))
        # ADR-006：审计只有元数据，正文一个字都不进日志。
        self.assertNotIn("改后内容", json.dumps(events[0], ensure_ascii=False))

    def test_update_with_string_tags_normalized(self) -> None:
        mem_id = self.session.add_memory("x")["item"]["id"]
        result = self.session.update_memory(mem_id, tags="solo")
        self.assertEqual(result["item"]["tags"], ["solo"])

    def test_update_missing_id_is_not_ok(self) -> None:
        before = self.session.list_memories()["count"]
        result = self.session.update_memory(9999, text="不存在")
        self.assertFalse(result["ok"])
        self.assertEqual(result["count"], before)

    def test_scope_filter_only_returns_matching(self) -> None:
        user_id = self.session.add_memory("用户记忆")["item"]["id"]
        agent_id = self.session.add_memory("模型记忆")["item"]["id"]
        self.session.update_memory(agent_id, scope="agent")

        self.assertEqual(
            [row["id"] for row in self.session.list_memories("user")["items"]],
            [user_id],
        )
        self.assertEqual(
            [row["id"] for row in self.session.list_memories("agent")["items"]],
            [agent_id],
        )
        self.assertEqual(self.session.list_memories()["count"], 2)

    def test_delete_takes_effect_immediately(self) -> None:
        mem_id = self.session.add_memory("待删")["item"]["id"]
        removed = self.session.delete_memory(mem_id)
        self.assertTrue(removed["removed"])
        self.assertEqual(removed["count"], 0)
        self.assertEqual(self.session.list_memories()["items"], [])

        again = self.session.delete_memory(mem_id)
        self.assertFalse(again["removed"])

        events = self._events("memory.delete")
        self.assertEqual([event["removed"] for event in events], [True, False])

    def test_invalid_scope_rejected_by_store_and_http(self) -> None:
        mem_id = self.session.add_memory("保持用户作用域")["item"]["id"]
        with self.assertRaises(ValueError):
            self.session.update_memory(mem_id, scope="global")

        status = self._status(
            "POST", "/api/memories/update", {"id": mem_id, "scope": "global"}
        )
        self.assertEqual(status, 400)
        # 失败不落任何改动。
        self.assertEqual(len(self.session.list_memories("user")["items"]), 1)
        self.assertEqual(self.session.list_memories("agent")["items"], [])


class HttpEditorTests(_Base):
    def test_update_endpoint_roundtrip(self) -> None:
        mem_id = self.session.add_memory("旧文本")["item"]["id"]
        data = self._request(
            "POST",
            "/api/memories/update",
            {"id": mem_id, "text": "新文本", "tags": ["t"], "scope": "agent"},
        )
        self.assertTrue(data["ok"])
        self.assertEqual(data["item"]["text"], "新文本")
        self.assertEqual(data["item"]["scope"], "agent")

        listed = self._request("GET", "/api/memories?scope=agent")
        self.assertEqual([row["id"] for row in listed["items"]], [mem_id])

    def test_get_memories_without_scope_returns_all(self) -> None:
        self.session.add_memory("一")
        self.session.add_memory("二")
        data = self._request("GET", "/api/memories")
        self.assertEqual(data["count"], 2)
        self.assertIsNone(data["scope"])
        self.assertEqual(len(data["items"]), 2)


class SettingsTests(_Base):
    def test_default_is_auto_write_enabled(self) -> None:
        data = self._request("GET", "/api/memories/settings")
        self.assertTrue(data["enabled"])
        self.assertTrue(data["autoWrite"])
        self.assertFalse(data["envLocked"])

    def test_toggle_persists_to_settings_file(self) -> None:
        data = self._request("POST", "/api/memories/settings", {"autoWrite": False})
        self.assertTrue(data["ok"])
        self.assertFalse(data["autoWrite"])

        self.assertFalse(self._request("GET", "/api/memories/settings")["autoWrite"])
        saved = json.loads((self.ws / "settings.json").read_text(encoding="utf-8"))
        self.assertIs(saved.get("memory_auto_write"), False)

        events = self._events("memory.settings")
        self.assertEqual([event["auto_write"] for event in events], [False])

    def test_non_bool_rejected(self) -> None:
        self.assertEqual(
            self._status("POST", "/api/memories/settings", {"autoWrite": "no"}), 400
        )

    def test_env_lock_blocks_ui_write(self) -> None:
        os.environ["VIBE_MEMORY_AUTO_WRITE"] = "1"
        try:
            self.assertTrue(self._request("GET", "/api/memories/settings")["envLocked"])
            self.assertEqual(
                self._status("POST", "/api/memories/settings", {"autoWrite": False}),
                400,
            )
        finally:
            os.environ.pop("VIBE_MEMORY_AUTO_WRITE", None)


class QoderPanelTests(_Base):
    """Qoder 式面板：三开关、卡片概览、展开条目。"""

    def test_three_switches_defaults(self) -> None:
        data = self._request("GET", "/api/memories/settings")
        self.assertTrue(data["globalEnabled"])
        self.assertTrue(data["projectEnabled"])
        self.assertFalse(data["globalEnvLocked"])
        self.assertFalse(data["projectEnvLocked"])

    def test_toggle_global_and_project(self) -> None:
        data = self._request(
            "POST", "/api/memories/settings", {"globalEnabled": False}
        )
        self.assertFalse(data["globalEnabled"])
        self.assertTrue(data["projectEnabled"], "只改传入的字段")
        saved = json.loads((self.ws / "settings.json").read_text(encoding="utf-8"))
        self.assertIs(saved.get("memory_global_enabled"), False)
        events = self._events("memory.settings")
        self.assertIs(events[-1]["global_enabled"], False)

        data = self._request(
            "POST", "/api/memories/settings", {"projectEnabled": False}
        )
        self.assertFalse(data["projectEnabled"])
        self.assertFalse(data["globalEnabled"], "上一次的改动要保持")
        # 热同步：remember 门控读 ToolContext 快照。
        self.assertFalse(self.session.agent.ctx.memory_project_enabled)

    def test_project_env_lock(self) -> None:
        os.environ["VIBE_MEMORY_PROJECT"] = "0"
        try:
            data = self._request("GET", "/api/memories/settings")
            self.assertFalse(data["projectEnabled"])
            self.assertTrue(data["projectEnvLocked"])
            self.assertEqual(
                self._status(
                    "POST", "/api/memories/settings", {"projectEnabled": True}
                ),
                400,
            )
        finally:
            os.environ.pop("VIBE_MEMORY_PROJECT", None)

    def test_overview_and_entries(self) -> None:
        from agent_core.memory import project_key_for

        self.session.add_memory("提交信息统一用中文", None, "user")
        self.session.add_memory("本仓库用 pnpm 跑脚本", None, "project")
        overview = self._request("GET", "/api/memories/overview")
        self.assertTrue(overview["enabled"])
        self.assertEqual(overview["global"]["count"], 1)
        self.assertTrue(overview["global"]["updatedAt"])
        keys = {p["key"]: p for p in overview["projects"]}
        ws_key = project_key_for(self.ws)
        self.assertIn(ws_key, keys)
        self.assertEqual(keys[ws_key]["count"], 1)
        self.assertEqual(keys[ws_key]["name"], self.ws.name)

        # 全局卡：不带 project 参数 → 只有 user 条目。
        glob = self._request("GET", "/api/memories/entries")
        self.assertEqual([i["text"] for i in glob["items"]], ["提交信息统一用中文"])
        # 项目卡：带 key → 该工作区的 project/agent 条目。
        proj = self._request(
            "GET", "/api/memories/entries?project=" + ws_key
        )
        self.assertEqual([i["text"] for i in proj["items"]], ["本仓库用 pnpm 跑脚本"])
        self.assertEqual(proj["items"][0]["project"], ws_key)
        self.assertTrue(proj["items"][0]["updatedAt"])


class RegistryGateTests(unittest.TestCase):
    """自动写入 = 是否注册 `remember`；默认态必须与改造前一致。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        self._agents: list[Agent] = []

    def tearDown(self) -> None:
        for agent in self._agents:
            if agent.memory is not None:
                agent.memory.close()
        self._tmp.cleanup()

    def _agent(self, name: str, **overrides) -> Agent:
        options = {
            "memory_enabled": True,
            "memory_db": str(self.ws / f"{name}.db"),
        }
        options.update(overrides)
        agent = Agent(Config.load(self.ws, **options), client=FakeClient(["完成"]))
        self._agents.append(agent)
        return agent

    def test_auto_write_off_hides_remember_tool(self) -> None:
        agent = self._agent("off", memory_auto_write=False)
        self.assertNotIn(REMEMBER, agent.registry.names())
        self.assertIsNotNone(agent.memory, "关闭自动写入不影响手工记忆库")

    def test_default_state_still_registers_remember(self) -> None:
        agent = self._agent("on")
        self.assertIn(REMEMBER, agent.registry.names())


if __name__ == "__main__":
    unittest.main()
