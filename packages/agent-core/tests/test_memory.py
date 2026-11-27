"""跨会话记忆（P2-15）测试。

四条纪律的落地验证：
1. 写入恒人审：`remember` 工具是 ``Risk.REVIEW``（「必须人审」用例是反向验证的锚点）;
2. 注入一律 `wrap_untrusted`：拼进系统提示的记忆正文必须被不可信块包裹；
3. 检索有上限：按词法相关度取 top-N，不相关不注入；
4. `VIBE_MEMORY=0` 时**不读不写**：不建库、不注入、不注册工具（行为与未实现前一致）。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.audit import AuditLog  # noqa: E402
from agent_core.config import Config  # noqa: E402
from agent_core.loop import Agent  # noqa: E402
from agent_core.memory import (  # noqa: E402
    MAX_TEXT_CHARS,
    MemoryLimitExceeded,
    MemoryStore,
)
from agent_core.sandbox import CommandGuard, PathGuard, Risk  # noqa: E402
from agent_core.tools import ToolContext, build_default_registry  # noqa: E402
from agent_core.tools.base import UNTRUSTED_BEGIN  # noqa: E402
from tests.test_agent_loop import FakeClient  # noqa: E402

REMEMBER = "remember"


class _Harness(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        self._stores: list[MemoryStore] = []

    def tearDown(self) -> None:
        # 先关连接再删目录：Windows 下未关闭的 sqlite 会锁住库文件，
        # 让临时目录清理报 PermissionError，变成假的测试失败。
        for store in self._stores:
            store.close()
        self._tmp.cleanup()

    def _store(self, name: str = "mem.db", **kwargs) -> MemoryStore:
        store = MemoryStore(self.ws / name, **kwargs)
        self._stores.append(store)
        return store

    def _ctx(self, store: MemoryStore | None) -> tuple[ToolContext, Config]:
        config = Config.load(self.ws, memory_enabled=False)
        audit = AuditLog(
            config.audit_path, session_id=config.session_id, enabled=config.audit_enabled
        )
        ctx = ToolContext(
            config=config,
            paths=PathGuard(config.workspace),
            commands=CommandGuard(config.workspace),
            audit=audit,
            memory_store=store,
        )
        return ctx, config

    def _events(self, config: Config, name: str) -> list[dict]:
        path = config.audit_path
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


class MemoryStoreTests(_Harness):
    def test_add_list_count_remove(self) -> None:
        store = self._store()
        rec = store.add("本仓库用 pytest -q 跑测试", tags=["test", "pytest"])
        self.assertEqual(store.count(), 1)
        self.assertEqual(rec.scope, "user")
        self.assertEqual(rec.tags, ("test", "pytest"))
        listed = store.list()
        self.assertEqual([r.id for r in listed], [rec.id])
        self.assertTrue(store.remove(rec.id))
        self.assertEqual(store.count(), 0)
        self.assertFalse(store.remove(rec.id))

    def test_empty_text_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self._store().add("   ")

    def test_overlong_text_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self._store().add("长" * (MAX_TEXT_CHARS + 1))

    def test_max_items_enforced(self) -> None:
        store = self._store(max_items=2)
        store.add("一")
        store.add("二")
        with self.assertRaises(MemoryLimitExceeded):
            store.add("三")

    def test_search_ranks_by_token_overlap(self) -> None:
        store = self._store()
        store.add("本仓库用 pytest 跑测试", tags=["test"])
        store.add("提交信息用中文")
        hits = store.search("pytest 怎么配置")
        self.assertEqual(len(hits), 1)
        self.assertIn("pytest", hits[0].text)

    def test_search_ignores_unrelated(self) -> None:
        store = self._store()
        store.add("本仓库用 pytest 跑测试")
        self.assertEqual(store.search("画一个圆形"), [])

    def test_search_limit_caps_results(self) -> None:
        store = self._store()
        for i in range(5):
            store.add(f"pytest 备注 {i}")
        self.assertEqual(len(store.search("pytest", limit=2)), 2)
        self.assertEqual(store.search("pytest", limit=0), [])

    def test_near_duplicate_is_merged_not_added(self) -> None:
        """同一句偏好反复记住时只留一条（Jaccard ≥ 0.85 合并）。"""
        store = self._store()
        first = store.add("本仓库使用 pytest 运行测试", tags=["test"])
        second = store.add("本仓库使用 pytest 运行测试。", tags=["python"])
        self.assertEqual(store.count(), 1)
        self.assertEqual(second.id, first.id)
        self.assertEqual(set(second.tags), {"test", "python"})

    def test_project_scope_is_isolated_by_workspace(self) -> None:
        """project 作用域按工作区键隔离：别的仓库既看不到、也搜不到。"""
        a = self._store("shared.db", project_key="aaa")
        b = self._store("shared.db", project_key="bbb")
        a.add("本仓库用 pnpm 跑脚本", scope="project")
        a.add("本仓库用 pnpm 跑脚本，锁文件是 pnpm-lock.yaml", scope="project")

        self.assertEqual(len(a.list(scope="project")), 2)
        self.assertEqual(b.list(scope="project"), [])
        self.assertEqual(b.list(), [], "「全部」视图也不能泄露其它工作区的 project 记忆")
        self.assertTrue(a.search("pnpm"))
        self.assertEqual(b.search("pnpm"), [], "其它工作区的 project 记忆不可见")


class QoderStoreTests(_Harness):
    """Qoder 化改造：agent 绑定工作区、updated_at/project_name、管理面聚合。"""

    def test_agent_memory_bound_to_workspace(self) -> None:
        """模型提议（agent）记忆归入当前工作区：别的仓库看不到、搜不到。"""
        a = self._store("shared.db", project_key="aaa", project_name="repo-a")
        b = self._store("shared.db", project_key="bbb")
        rec = a.add("本仓库用 pytest 跑测试", scope="agent")
        self.assertEqual(rec.project, "aaa")
        self.assertEqual(rec.project_name, "repo-a")
        self.assertEqual(b.list(), [], "其它工作区的 agent 记忆不可见")
        self.assertEqual(b.search("pytest"), [], "其它工作区的 agent 记忆不可注入")
        self.assertEqual(len(a.list()), 1)
        self.assertEqual(len(a.list(scope="agent")), 1)

    def test_user_memory_stays_global(self) -> None:
        a = self._store("shared.db", project_key="aaa")
        b = self._store("shared.db", project_key="bbb")
        rec = a.add("提交信息用中文", scope="user")
        self.assertEqual(rec.project, "")
        self.assertEqual(len(b.list()), 1, "user 记忆跨工作区可见")
        self.assertTrue(b.search("提交信息"))

    def test_updated_at_and_project_name(self) -> None:
        store = self._store(project_key="k1", project_name="无人机")
        rec = store.add("本仓库用 pnpm", scope="project")
        self.assertEqual(rec.updated_at, rec.created_at)
        self.assertEqual(rec.project_name, "无人机")
        edited = store.update(rec.id, text="本仓库用 pnpm 装依赖")
        assert edited is not None
        self.assertTrue(edited.updated_at)
        merged = store.add("本仓库用 pnpm 装依赖。", scope="project")
        self.assertEqual(merged.id, rec.id, "近似重复应合并")
        self.assertTrue(merged.updated_at)
        d = merged.to_dict()
        self.assertIn("updatedAt", d)
        self.assertIn("projectName", d)

    def test_group_summary_and_admin_list(self) -> None:
        a = self._store("shared.db", project_key="aaa", project_name="alpha")
        b = self._store("shared.db", project_key="bbb", project_name="beta")
        a.add("全局偏好", scope="user")
        a.add("alpha 用 pytest", scope="agent")
        b.add("beta 用 pnpm", scope="project")
        # 管理面跨工作区：a 能看到 b 的卡（只有聚合，没有正文）。
        summary = a.group_summary()
        self.assertEqual(summary["global"]["count"], 1)
        keys = {p["key"]: p for p in summary["projects"]}
        self.assertIn("aaa", keys)
        self.assertIn("bbb", keys)
        self.assertEqual(keys["aaa"]["name"], "alpha")
        self.assertEqual(keys["aaa"]["count"], 1)
        self.assertEqual(keys["bbb"]["count"], 1)
        # admin_list：None → 全局；key → 该工作区的 project/agent 条目。
        self.assertEqual([r.text for r in a.admin_list(None)], ["全局偏好"])
        self.assertEqual([r.text for r in a.admin_list("bbb")], ["beta 用 pnpm"])
        self.assertEqual([r.text for r in a.admin_list("aaa")], ["alpha 用 pytest"])

    def test_old_schema_migrated(self) -> None:
        """老库（无 updated_at/project_name 列）打开即迁移，历史行回填 created_at。"""
        import sqlite3

        db = self.ws / "legacy.db"
        conn = sqlite3.connect(str(db))
        conn.execute(
            "CREATE TABLE memories ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " scope TEXT NOT NULL DEFAULT 'user',"
            " project TEXT NOT NULL DEFAULT '',"
            " text TEXT NOT NULL,"
            " tags TEXT NOT NULL DEFAULT '',"
            " hits INTEGER NOT NULL DEFAULT 0,"
            " created_at TEXT NOT NULL,"
            " source_digest TEXT NOT NULL DEFAULT '')"
        )
        conn.execute(
            "INSERT INTO memories (scope, text, created_at)"
            " VALUES ('user', '老记忆', '2026-01-01T00:00:00')"
        )
        conn.commit()
        conn.close()
        store = self._store("legacy.db")
        rows = store.list()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].updated_at, "2026-01-01T00:00:00", "迁移应回填 created_at")
        self.assertEqual(rows[0].project_name, "")


class RememberToolTests(_Harness):
    def test_remember_requires_review(self) -> None:
        spec = build_default_registry(memory=True).get(REMEMBER)
        assert spec is not None
        # 写入记忆会被注入后续每轮提示，是持久化注入面 —— 恒人审（ADR-008）
        self.assertEqual(spec.risk, Risk.REVIEW)

    def test_remember_not_registered_when_memory_disabled(self) -> None:
        self.assertNotIn(REMEMBER, build_default_registry(memory=False).names())
        self.assertIn(REMEMBER, build_default_registry(memory=True).names())

    def test_remember_writes_and_audits(self) -> None:
        store = self._store()
        ctx, config = self._ctx(store)
        registry = build_default_registry(memory=True)
        result = registry.execute(
            ctx, REMEMBER, {"text": "本仓库用 pytest -q 跑测试", "tags": ["test"]}
        )
        self.assertTrue(result.ok, result.content)
        self.assertEqual(store.count(), 1)
        self.assertEqual(store.list()[0].scope, "agent")
        events = self._events(config, "memory.add")
        self.assertEqual(len(events), 1)
        # 审计只记元数据：正文（text）绝不出现
        self.assertNotIn("text", events[0])
        self.assertEqual(events[0]["chars"], len("本仓库用 pytest -q 跑测试"))

    def test_remember_without_store_reports_disabled(self) -> None:
        ctx, _ = self._ctx(None)
        registry = build_default_registry(memory=True)
        result = registry.execute(ctx, REMEMBER, {"text": "随便记点什么"})
        self.assertFalse(result.ok)
        self.assertIn("未启用", result.content)

    def test_remember_blocked_when_project_disabled(self) -> None:
        """Qoder 式项目记忆开关关闭时，remember 明确拒绝而不是静默成功。"""
        store = self._store()
        ctx, _ = self._ctx(store)
        ctx.memory_project_enabled = False
        registry = build_default_registry(memory=True)
        result = registry.execute(ctx, REMEMBER, {"text": "本仓库用 pytest 跑测试"})
        self.assertFalse(result.ok)
        self.assertIn("项目记忆已停用", result.content)
        self.assertEqual(store.count(), 0)


class AgentMemoryTests(_Harness):
    def _agent(self, steps, store: MemoryStore | None, **overrides) -> Agent:
        config = Config.load(self.ws, memory_enabled=True, memory_db="", **overrides)
        return Agent(
            config,
            client=FakeClient(steps),
            approver=lambda request: "approve",
            memory=store,
        )

    def test_injection_is_wrapped_untrusted(self) -> None:
        store = self._store()
        store.add("本仓库用 pytest -q 跑测试", tags=["test"])
        agent = self._agent(["完成"], store)
        agent.run("帮我看下 pytest 怎么配")
        content = agent.messages[0]["content"]
        self.assertIn("## 记忆", content)
        self.assertIn("pytest", content)
        # 记忆正文属不可信内容：进提示词前必须被包裹
        self.assertIn(UNTRUSTED_BEGIN, content)

    def test_unrelated_task_gets_no_memory(self) -> None:
        store = self._store()
        store.add("本仓库用 pytest -q 跑测试")
        agent = self._agent(["完成"], store)
        agent.run("画一个圆形")
        self.assertNotIn("## 记忆", agent.messages[0]["content"])

    def test_injection_respects_limit_and_audits(self) -> None:
        store = self._store()
        for i in range(4):
            store.add(f"pytest 备注 {i}")
        agent = self._agent(["完成"], store, memory_inject_limit=2)
        agent.run("pytest")
        events = self._events(agent.config, "memory.inject")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["count"], 2)
        self.assertNotIn("text", events[0])

    def test_injection_respects_token_budget(self) -> None:
        """C：条数没超但 token 预算超了时，后面的记忆不注入。"""
        store = self._store()
        store.add("pytest 长" + "长" * 200)
        store.add("pytest 短")
        agent = self._agent(
            ["完成"], store, memory_inject_limit=5, memory_inject_tokens=20
        )
        agent.run("pytest 长")
        content = agent.messages[0]["content"]
        self.assertIn("长", content, "首条即使超预算也保留，否则等于完全不注入")
        self.assertNotIn("pytest 短", content, "预算用完后必须停止追加")

    def test_reset_restores_base_prompt(self) -> None:
        store = self._store()
        store.add("本仓库用 pytest 跑测试")
        agent = self._agent(["完成"], store)
        agent.run("pytest")
        self.assertIn("## 记忆", agent.messages[0]["content"])
        agent.reset()
        self.assertEqual(agent.messages[0]["content"], agent._base_system_prompt)
        self.assertNotIn("## 记忆", agent.messages[0]["content"])

    def test_disabled_does_not_touch_memory(self) -> None:
        db = self.ws / "should-not-exist.db"
        config = Config.load(self.ws, memory_enabled=False, memory_db=str(db))
        agent = Agent(config, client=FakeClient(["完成"]), approver=lambda r: "approve")
        self.assertIsNone(agent.memory)
        self.assertNotIn(REMEMBER, agent.registry.names())
        agent.run("pytest 怎么配")
        self.assertNotIn("## 记忆", agent.messages[0]["content"])
        self.assertFalse(db.exists(), "关闭记忆时不应创建记忆库文件")

    def test_global_switch_blocks_user_injection(self) -> None:
        """全局记忆开关关闭：user 记忆不注入，但 project 记忆照常。"""
        store = self._store(project_key="ws1")
        store.add("提交信息统一用中文", scope="user")
        store.add("本仓库用 pytest 跑测试", scope="project")
        agent = self._agent(["完成"], store, memory_global_enabled=False)
        agent.run("pytest 提交信息")
        content = agent.messages[0]["content"]
        self.assertIn("## 记忆", content)
        self.assertIn("pytest", content)
        section = content.split("## 记忆", 1)[1]
        self.assertNotIn("提交信息统一用中文", section)

    def test_project_switch_blocks_workspace_injection(self) -> None:
        """项目记忆开关关闭：project/agent 记忆不注入，user 记忆照常。"""
        store = self._store(project_key="ws1")
        store.add("提交信息统一用中文", scope="user")
        store.add("本仓库用 pytest 跑测试", scope="project")
        store.add("本仓库用 ruff 格式化", scope="agent")
        agent = self._agent(["完成"], store, memory_project_enabled=False)
        agent.run("pytest ruff 提交信息")
        content = agent.messages[0]["content"]
        self.assertIn("## 记忆", content)
        section = content.split("## 记忆", 1)[1]
        self.assertIn("提交信息统一用中文", section)
        self.assertNotIn("pytest 跑测试", section)
        self.assertNotIn("ruff 格式化", section)


if __name__ == "__main__":
    unittest.main()