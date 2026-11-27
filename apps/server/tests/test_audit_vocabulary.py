"""审计词表三处同步守卫（M35-H5）的用例。

守卫脚本在仓库根的 `scripts/check_audit_vocabulary.py`。这里两路验证：

- **真跑一遍脚本**（子进程），确认当前仓库的客户端词表、服务端 schema、
  跨端样本三处一致；
- **假数据逐条验证** A–E 五个检查项，确认任何一种缺口都会让脚本变红。

真仓库为什么走子进程：脚本要同时 import `agent_core` 与 `vibe_server`，
还会把 `apps/server` 插到 `sys.path` 最前。在 pytest 进程里做这些改动会
污染其他测试（尤其是两侧同名的 `tests` 包）。子进程的 `sys.path` 独立，
跑完即弃。
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "check_audit_vocabulary.py"


def _load_guard():
    """按路径加载守卫脚本，避免 `scripts` 目录没有包名的问题。"""
    spec = importlib.util.spec_from_file_location("check_audit_vocabulary", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _rule(upload: str, **fields: tuple[str, str]):
    """造一条只带 upload/fields 的假规则（fields 键=目标字段，值=(本地, 变换)）。"""
    return SimpleNamespace(upload=upload, fields=fields)


class RepositoryConsistencyTests(unittest.TestCase):
    def test_repository_is_in_sync(self) -> None:
        """当前仓库基线必须通过 —— 否则任何一处漏登记都会直接变红。"""
        completed = subprocess.run(
            [sys.executable, str(SCRIPT)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn("检查通过", completed.stdout)


class ContractCheckTests(unittest.TestCase):
    """A 词表 → schema；B schema → 词表。"""

    def setUp(self):
        self.guard = _load_guard()

    def test_aligned_contract_passes(self) -> None:
        rules = {
            "agent.run.start": _rule(
                "agent.run.start",
                task_chars=("prompt_chars", "int"),
                task_digest=("prompt", "digest"),
            )
        }
        schema = {"agent.run.start": {"task_chars": "int", "task_digest": "digest"}}
        self.assertEqual(self.guard.check_contract(rules, schema, frozenset()), [])

    def test_unknown_upload_type_is_reported(self) -> None:
        rules = {"demo.event": _rule("demo.event", count=("count", "int"))}
        problems = self.guard.check_contract(rules, {}, frozenset())
        self.assertEqual(len(problems), 1)
        self.assertIn("demo.event", problems[0])
        self.assertIn("没有这个事件类型", problems[0])

    def test_field_outside_server_schema_is_reported(self) -> None:
        rules = {
            "demo.event": _rule(
                "demo.event",
                count=("count", "int"),
                note_digest=("note", "digest"),
            )
        }
        schema = {"demo.event": {"count": "int"}}
        problems = self.guard.check_contract(rules, schema, frozenset())
        self.assertEqual(len(problems), 1)
        self.assertIn("note_digest", problems[0])
        self.assertIn("不在服务端契约内", problems[0])

    def test_schema_type_without_rule_is_reported(self) -> None:
        problems = self.guard.check_contract({}, {"demo.event": {"count": "int"}},
                                            frozenset())
        self.assertEqual(len(problems), 1)
        self.assertIn("客户端词表没有规则", problems[0])

    def test_server_emitted_type_is_exempt(self) -> None:
        """服务端自产的事件不要求客户端有规则映射。"""
        problems = self.guard.check_contract(
            {}, {"gateway.request": {"path": "path"}}, frozenset({"gateway.request"})
        )
        self.assertEqual(problems, [])


class SampleCheckTests(unittest.TestCase):
    """C 样本 → 词表；D 词表 → 样本；E 样本覆盖本地字段。"""

    def setUp(self):
        self.guard = _load_guard()

    def test_complete_samples_pass(self) -> None:
        rules = {
            "demo.event": _rule(
                "demo.event",
                status=("status", "str"),
                count=("count", "int"),
            )
        }
        samples = {"demo.event": {"event": "demo.event", "status": "ok", "count": 1}}
        self.assertEqual(self.guard.check_samples(samples, rules), [])

    def test_unclassified_sample_is_reported(self) -> None:
        samples = {"demo.event": {"event": "demo.event"}}
        problems = self.guard.check_samples(samples, {})
        self.assertEqual(len(problems), 1)
        self.assertIn("没有词表规则", problems[0])

    def test_uploading_rule_without_sample_is_reported(self) -> None:
        rules = {"demo.event": _rule("demo.event", count=("count", "int"))}
        problems = self.guard.check_samples({}, rules)
        self.assertEqual(len(problems), 1)
        self.assertIn("跨端样本里没有它", problems[0])

    def test_sample_missing_local_field_is_reported(self) -> None:
        rules = {"demo.event": _rule("demo.event", count=("count", "int"))}
        samples = {"demo.event": {"event": "demo.event"}}
        problems = self.guard.check_samples(samples, rules)
        self.assertEqual(len(problems), 1)
        self.assertIn("缺少规则读取的字段", problems[0])
        self.assertIn("count", problems[0])

    def test_local_only_rule_does_not_require_sample(self) -> None:
        """纯本地事件（upload 为空）不需要跨端样本。"""
        rules = {"agent.llm.error": _rule("", error=("error", "digest"))}
        self.assertEqual(self.guard.check_samples({}, rules), [])


if __name__ == "__main__":
    unittest.main()
