"""对话固化为 Skill 的宿主端点与热加载测试（M36-A）。

覆盖：

1. `POST /api/skills/draft`：用会话消息 + 一次性模型调用产出可编辑草稿；
2. `POST /api/skills/save` / `GET /api/skills` / `POST /api/skills/delete`：落盘、列出、删除；
3. 重名未勾选覆盖 → 400；
4. 启用开关 `skillsEnabled` 经 `/api/settings` 切换后 `agent.skills` 热加载；
5. 审计只记元数据，正文不出机（ADR-006）。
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

_SKILL_MD = (
    "---\nname: 补类型注解\ndescription: 需要补全类型时\n---\n\n"
    "## 步骤\n1. 用 read_file 看现状\n2. 用 edit_file 补注解\n"
)


class _DraftClient:
    """chat 返回一份合法 SKILL.md，供蒸馏端点解析。"""

    def complete(self, prefix, suffix="", max_tokens=None, fim=True):
        return "", "fim"

    def chat(self, messages, tools=None, temperature=None):
        return ChatResponse(content=_SKILL_MD)


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        self._env = {key: os.environ.get(key) for key in ("VIBE_SETTINGS", "VIBE_SKILLS")}
        os.environ["VIBE_SETTINGS"] = str(self.ws / "settings.json")
        os.environ.pop("VIBE_SKILLS", None)
        self.host = HostServer(self._config(), port=0, client=_DraftClient())
        self.host.start_background()
        self.session = self.host.ctx.session
        self.base = f"http://127.0.0.1:{self.host.port}"
        self.token = self.host.guard.token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        self.session.close()
        self.host.shutdown()
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def _config(self, **overrides) -> Config:
        options = {"memory_enabled": False, "skills_enabled": True}
        options.update(overrides)
        return Config.load(self.ws, **options)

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

    def _audit_lines(self) -> list[dict]:
        path = self.session.agent.config.audit_path
        if not path.exists():
            return []
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                out.append(json.loads(line))
        return out


class DraftEndpointTests(_Base):
    def test_draft_from_conversation(self) -> None:
        self.session.agent.messages = [
            {"role": "user", "content": "帮我给这个项目补类型注解"},
            {"role": "assistant", "content": "好的，先读文件再逐个补"},
        ]
        res = self._request("POST", "/api/skills/draft", {})
        draft = res["draft"]
        self.assertEqual(draft["name"], "补类型注解")
        self.assertEqual(draft["description"], "需要补全类型时")
        self.assertIn("read_file", draft["body"])

    def test_draft_empty_conversation_is_400(self) -> None:
        self.session.agent.messages = []
        self.assertEqual(self._status("POST", "/api/skills/draft", {}), 400)


class SaveListDeleteTests(_Base):
    def test_save_then_list_then_delete(self) -> None:
        saved = self._request(
            "POST", "/api/skills/save",
            {"name": "我的技能", "description": "d", "body": "## 步骤\n1. 做A"},
        )
        self.assertTrue(saved["ok"])
        source = saved["item"]["source"]
        self.assertTrue((self.ws / self.session.agent.config.skills_dir / Path(source)).is_file())

        listed = self._request("GET", "/api/skills")
        self.assertIn("我的技能", [s["name"] for s in listed["skills"]])
        self.assertTrue(listed["skillsEnabled"])

        deleted = self._request("POST", "/api/skills/delete", {"name": "我的技能"})
        self.assertTrue(deleted["removed"])
        after = self._request("GET", "/api/skills")
        self.assertNotIn("我的技能", [s["name"] for s in after["skills"]])

    def test_duplicate_save_is_400_without_overwrite(self) -> None:
        body = {"name": "同名", "description": "d", "body": "b"}
        self._request("POST", "/api/skills/save", body)
        self.assertEqual(self._status("POST", "/api/skills/save", body), 400)
        # 显式覆盖则成功
        self._request("POST", "/api/skills/save", {**body, "overwrite": True})

    def test_empty_body_is_400(self) -> None:
        self.assertEqual(
            self._status("POST", "/api/skills/save", {"name": "n", "body": "   "}), 400
        )


class SkillsEnabledHotReloadTests(_Base):
    def test_toggle_reloads_agent_skills(self) -> None:
        # 先固化一个技能到目录
        self._request(
            "POST", "/api/skills/save",
            {"name": "热加载技能", "description": "d", "body": "正文"},
        )
        # 关闭：agent.skills 应为空（默认关时不加载，提示词逐字节回到改造前）
        self._request("POST", "/api/settings", {"skillsEnabled": False})
        self.assertEqual([s.name for s in self.session.agent.skills], [])
        # 开启：重扫目录，技能出现
        self._request("POST", "/api/settings", {"skillsEnabled": True})
        self.assertIn("热加载技能", [s.name for s in self.session.agent.skills])


class AuditMetadataTests(_Base):
    def test_audit_records_metadata_only(self) -> None:
        secret = "绝不该出现在审计里的技能正文SECRET"
        self.session.agent.messages = [
            {"role": "user", "content": "做一个任务"},
            {"role": "assistant", "content": "完成"},
        ]
        self._request("POST", "/api/skills/draft", {})
        self._request(
            "POST", "/api/skills/save",
            {"name": "审计技能", "description": "d", "body": secret},
        )
        self._request("POST", "/api/skills/delete", {"name": "审计技能"})
        blob = json.dumps(self._audit_lines(), ensure_ascii=False)
        self.assertNotIn(secret, blob)
        events = {e["event"] for e in self._audit_lines()}
        self.assertTrue({"skill.draft", "skill.save", "skill.delete"} <= events)


if __name__ == "__main__":
    unittest.main()
