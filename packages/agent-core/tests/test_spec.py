"""Spec 驱动开发（M35-D）的数据层与 CLI 用例。

盯住四条容易被静默破坏的契约：

1. **草稿不落盘**：`/spec <目标>` 只触发一次模型轮次，工作区里不出现任何文件；
2. **已确认 spec 不能被静默改写**：台账 digest 相同时幂等，不同时必须 confirm；
3. **验收三态如实**：有 check 的跑只读核验（通过/失败），没 check 的记「未执行」，
   不猜、不伪造；
4. **关闭态一致**：`VIBE_SPEC=0` 时命令帮助与工具清单不出现 spec 痕迹。
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.audit import AuditLog  # noqa: E402
from agent_core.cli import handle_slash  # noqa: E402
from agent_core.config import Config  # noqa: E402
from agent_core.errors import ToolError  # noqa: E402
from agent_core.host.session import Session  # noqa: E402
from agent_core.sandbox import CommandGuard, PathGuard  # noqa: E402
from agent_core.spec import SpecError, SpecService  # noqa: E402
from agent_core.tools import ToolContext, build_default_registry  # noqa: E402
from agent_core.tools.spec import SPEC_TASKS_SPEC, SPEC_WRITE_SPEC  # noqa: E402
from tests.test_agent_loop import FakeClient  # noqa: E402

SPEC_BODY = """# SPEC: 登录失败文案

## 目标
登录失败时给出可行动的中文提示。

## 非目标
不改鉴权逻辑。

## 验收条件
- A1 app.py 含 hello
- A2 missing.txt 存在
- A3 人工确认文案语气

## 风险
文案与日志不一致。

## 影响面
app.py 与前端提示。
"""


def _acceptance() -> list[dict]:
    return [
        {"text": "app.py 含 hello",
         "check": {"type": "file_contains", "path": "app.py", "text": "hello"}},
        {"text": "missing.txt 存在",
         "check": {"type": "file_exists", "path": "missing.txt"}},
        {"text": "人工确认文案语气"},
    ]


class _AuditSpy:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def record(self, event: str, **fields) -> None:
        self.calls.append((event, fields))


class SpecServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        self.spy = _AuditSpy()
        self.service = SpecService(self.ws, audit=self.spy)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ---- 落盘与台账 ----
    def test_write_persists_markdown_and_ledger(self) -> None:
        result = self.service.write(slug="login-copy", title="登录失败文案",
                                    markdown=SPEC_BODY, acceptance=_acceptance())
        path = self.ws / "docs" / "specs" / "login-copy.md"
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_text(encoding="utf-8"), SPEC_BODY)
        self.assertEqual(result["digest"],
                         hashlib.sha256(SPEC_BODY.encode("utf-8")).hexdigest())

        ledger = json.loads((self.ws / ".vibe" / "specs.json").read_text(encoding="utf-8"))
        self.assertEqual(ledger["active"], "login-copy")
        entry = ledger["specs"][0]
        self.assertEqual([a["id"] for a in entry["acceptance"]], ["A1", "A2", "A3"])
        self.assertIsNone(entry["acceptance"][2]["check"])

        event, fields = self.spy.calls[0]
        self.assertEqual(event, "spec.write")
        self.assertEqual(set(fields), {"slug", "digest", "items", "overwrite", "ok"})
        self.assertNotIn(SPEC_BODY, json.dumps(fields, ensure_ascii=False))

    def test_same_content_is_idempotent(self) -> None:
        self.service.write(slug="login-copy", title="T", markdown=SPEC_BODY,
                           acceptance=_acceptance())
        second = self.service.write(slug="login-copy", title="T", markdown=SPEC_BODY,
                                    acceptance=_acceptance())
        self.assertTrue(second["overwrite"])

    def test_changed_content_requires_confirm(self) -> None:
        self.service.write(slug="login-copy", title="T", markdown=SPEC_BODY,
                           acceptance=_acceptance())
        changed = SPEC_BODY.replace("可行动", "更明确")
        with self.assertRaises(SpecError):
            self.service.write(slug="login-copy", title="T", markdown=changed,
                               acceptance=_acceptance())
        self.assertEqual(
            (self.ws / "docs" / "specs" / "login-copy.md").read_text(encoding="utf-8"),
            SPEC_BODY,
        )
        result = self.service.write(slug="login-copy", title="T", markdown=changed,
                                    acceptance=_acceptance(), confirm=True)
        self.assertNotEqual(result["digest"],
                            hashlib.sha256(SPEC_BODY.encode("utf-8")).hexdigest())

    # ---- 输入校验 ----
    def test_rejects_bad_slug_and_markdown(self) -> None:
        for slug in ("Bad Slug", "../x", "", "a" * 60):
            with self.subTest(slug=slug), self.assertRaises(SpecError):
                self.service.write(slug=slug, title="T", markdown=SPEC_BODY,
                                   acceptance=_acceptance())
        with self.assertRaises(SpecError):
            self.service.write(slug="ok", title="T", markdown="# SPEC: x\n## 目标\n只有目标",
                               acceptance=_acceptance())
        with self.assertRaises(SpecError):
            self.service.write(slug="ok", title="T", markdown=SPEC_BODY, acceptance=[])

    def test_rejects_escaping_check_paths(self) -> None:
        for bad in ("../x", "C:\\x", ".vibe/x", ".git/x"):
            with self.subTest(path=bad), self.assertRaises(SpecError):
                self.service.write(
                    slug="demo", title="T", markdown=SPEC_BODY,
                    acceptance=[{"text": "x", "check": {"type": "file_exists", "path": bad}}],
                )
        self.assertFalse((self.ws / "docs").exists(), "校验失败时不应写入任何文件")

    def test_corrupt_ledger_is_reported_not_overwritten(self) -> None:
        ledger = self.ws / ".vibe" / "specs.json"
        ledger.parent.mkdir(parents=True)
        ledger.write_text("{not json", encoding="utf-8")
        with self.assertRaises(SpecError):
            self.service.list_specs()
        self.assertEqual(ledger.read_text(encoding="utf-8"), "{not json")

    # ---- D3 转任务 ----
    def test_convert_tasks_groups_by_path_and_keeps_plain(self) -> None:
        acceptance = [
            {"text": "a 含 x", "check": {"type": "file_exists", "path": "src/a.py"}},
            {"text": "a 含 y", "check": {"type": "file_exists", "path": "src/a.py"}},
            {"text": "b 存在", "check": {"type": "file_exists", "path": "src/b.py"}},
            {"text": "人工确认"},
        ]
        self.service.write(slug="demo", title="T", markdown=SPEC_BODY, acceptance=acceptance)
        result = self.service.convert_tasks()
        plan = result["plan"]
        self.assertEqual(len(plan), 3)
        self.assertEqual(plan[0]["outputs"], ["src/a.py"])
        self.assertEqual(len(plan[0]["acceptance"]), 2)
        self.assertEqual(plan[2]["outputs"], [])
        # validate_plan() 会把纯文本验收归一成 {text, check: None}
        self.assertEqual(plan[2]["acceptance"][0], {"text": "人工确认", "check": None})
        self.assertEqual(result["spec"]["slug"], "demo")

    def test_convert_tasks_rejects_more_than_24(self) -> None:
        acceptance = [
            {"text": f"文件 {i}", "check": {"type": "file_exists", "path": f"f{i}.txt"}}
            for i in range(25)
        ]
        self.service.write(slug="demo", title="T", markdown=SPEC_BODY, acceptance=acceptance)
        with self.assertRaises(SpecError):
            self.service.convert_tasks()

    def test_convert_tasks_without_spec(self) -> None:
        with self.assertRaises(SpecError):
            self.service.convert_tasks()

    # ---- D4 报告 ----
    def test_verify_writes_tri_state_report(self) -> None:
        (self.ws / "app.py").write_text("print('hello')\n", encoding="utf-8")
        self.service.write(slug="demo", title="T", markdown=SPEC_BODY,
                           acceptance=_acceptance())
        service = SpecService(
            self.ws,
            audit=self.spy,
            verify=lambda: {"status": "passed", "command": "pytest -q",
                            "exitCode": 0, "durationMs": 12},
        )
        result = service.verify_spec()
        states = [item["result"] for item in result["results"]]
        self.assertEqual(states, ["passed", "failed", "skipped"])
        self.assertEqual(result["counts"], {"passed": 1, "failed": 1, "skipped": 1})
        self.assertEqual(result["results"][0]["evidence"], "sv-demo-1")
        self.assertEqual(result["results"][2]["evidence"], "")

        report = (self.ws / result["reportPath"]).read_text(encoding="utf-8")
        self.assertIn("pytest -q", report)
        self.assertIn("通过 1 / 失败 1 / 未执行 1", report)
        self.assertIn("sv-demo-1", report)

        ledger = json.loads((self.ws / ".vibe" / "specs.json").read_text(encoding="utf-8"))
        last = ledger["specs"][0]["lastVerify"]
        self.assertEqual(last["status"], "passed")
        self.assertEqual(last["results"],
                         [{"id": "A1", "result": "passed"},
                          {"id": "A2", "result": "failed"},
                          {"id": "A3", "result": "skipped"}])

        event, fields = self.spy.calls[-1]
        self.assertEqual(event, "spec.verify")
        self.assertEqual(set(fields), {"slug", "digest", "status", "passed", "failed",
                                       "skipped", "evidence_count"})
        self.assertNotIn("pytest -q", json.dumps(fields, ensure_ascii=False))

    def test_verify_without_spec_fails(self) -> None:
        with self.assertRaises(SpecError):
            self.service.verify_spec()

    def test_summary_survives_corrupt_ledger(self) -> None:
        ledger = self.ws / ".vibe" / "specs.json"
        ledger.parent.mkdir(parents=True)
        ledger.write_text("{oops", encoding="utf-8")
        self.assertIsNone(self.service.summary())

    def test_summary_marks_unverified_as_skipped(self) -> None:
        self.service.write(slug="demo", title="T", markdown=SPEC_BODY,
                           acceptance=_acceptance())
        summary = self.service.summary()
        self.assertEqual(summary["slug"], "demo")
        self.assertEqual([a["result"] for a in summary["acceptance"]],
                         ["skipped", "skipped", "skipped"])


class SpecToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        config = Config.load(self.ws)
        from dataclasses import replace

        self.config = replace(config, spec_enabled=True)
        self.ctx = ToolContext(
            config=self.config,
            paths=PathGuard(self.config.workspace, allow_sensitive=False),
            commands=CommandGuard(self.config.workspace, allow_network=False),
            audit=AuditLog(self.config.audit_path, session_id=self.config.session_id,
                           enabled=False),
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, **overrides):
        args = {"slug": "demo", "title": "T", "markdown": SPEC_BODY,
                "acceptance": _acceptance()}
        args.update(overrides)
        return SPEC_WRITE_SPEC.handler(self.ctx, args)

    def test_tool_writes_and_reports(self) -> None:
        result = self._write()
        self.assertTrue(result.ok)
        self.assertIn("docs/specs/demo.md", result.content)
        self.assertTrue((self.ws / "docs" / "specs" / "demo.md").is_file())

    def test_tool_raises_on_unconfirmed_rewrite(self) -> None:
        self._write()
        changed = SPEC_BODY.replace("可行动", "更明确")
        with self.assertRaises(ToolError):
            self._write(markdown=changed)
        self.assertEqual(
            (self.ws / "docs" / "specs" / "demo.md").read_text(encoding="utf-8"),
            SPEC_BODY,
        )

    def test_tool_without_gate_is_rejected(self) -> None:
        self.config = Config.load(self.ws)  # 默认关
        self.ctx = ToolContext(
            config=self.config,
            paths=PathGuard(self.config.workspace, allow_sensitive=False),
            commands=CommandGuard(self.config.workspace, allow_network=False),
            audit=AuditLog(self.config.audit_path, session_id=self.config.session_id,
                           enabled=False),
        )
        with self.assertRaises(ToolError):
            self._write()

    def test_tasks_tool_returns_plan_summary(self) -> None:
        self._write()
        result = SPEC_TASKS_SPEC.handler(self.ctx, {})
        self.assertTrue(result.ok)
        self.assertEqual(result.meta["tasks"], 3)  # 两个路径分组 + 一条纯文本验收
        self.assertIn("spec_tasks", result.content)

    def test_previewer_never_touches_disk(self) -> None:
        preview = SPEC_WRITE_SPEC.preview(self.ctx, {
            "slug": "demo", "markdown": SPEC_BODY, "acceptance": _acceptance(),
        })
        self.assertEqual(preview.kind, "text")
        self.assertIn("docs/specs/demo.md", preview.summary)
        self.assertFalse((self.ws / ".vibe").exists())


class SpecClosedStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _session(self, enabled: bool) -> Session:
        from dataclasses import replace

        config = replace(Config.load(self.ws, audit_enabled=False), spec_enabled=enabled)
        return Session(config, client=FakeClient([[("list_dir", {})], "好。"]))

    def test_tools_absent_when_disabled(self) -> None:
        names = build_default_registry().names()
        self.assertNotIn("spec_write", names)
        self.assertNotIn("spec_tasks", names)
        self.assertIn("spec_write", build_default_registry(spec=True).names())

    def test_help_text_unchanged_when_disabled(self) -> None:
        session = self._session(False)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            handle_slash("/help", session.agent, session.config)
        self.assertNotIn("Spec 驱动开发", out.getvalue())

        session = self._session(True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            handle_slash("/help", session.agent, session.config)
        self.assertIn("Spec 驱动开发", out.getvalue())

    def test_spec_command_unknown_when_disabled(self) -> None:
        session = self._session(False)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            handle_slash("/spec 加个文案", session.agent, session.config)
        self.assertIn("未知命令", err.getvalue())
        self.assertFalse((self.ws / "docs").exists())

    def test_draft_does_not_touch_disk(self) -> None:
        session = self._session(True)
        with contextlib.redirect_stdout(io.StringIO()):
            handle_slash("/spec 给登录失败加文案", session.agent, session.config)
        self.assertFalse((self.ws / "docs").exists())
        self.assertFalse((self.ws / ".vibe" / "specs.json").exists())
        self.assertTrue(any("登录失败加文案" in str(m) for m in session.agent.messages),
                        "目标应进入对话历史（草稿在对话里产出）")


if __name__ == "__main__":
    unittest.main()
