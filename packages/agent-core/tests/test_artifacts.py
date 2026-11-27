"""办公产物（M35-G 最小路径）—— 渲染、门控与落盘审批。

三条最要紧的不变量：

1. **渲染是纯函数**：坏输入报错，绝不静默截断成半份 CSV / HTML；
2. **门控关闭时工具不存在**：默认注册表与只读注册表都不能出现 ``artifact_write``；
3. **落盘复用 write_file 管线**：覆盖要显式 ``overwrite=true``，越界由 PathGuard
   拦下，审计事件仍是 ``tool.write_file``（不新增通道、不新增审计类型）。
"""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from agent_core.artifacts import (
    ArtifactError,
    render_csv,
    render_html,
    render_markdown,
)
from agent_core.audit import AuditLog
from agent_core.config import Config
from agent_core.sandbox import CommandGuard, PathGuard
from agent_core.tools import build_default_registry, build_readonly_registry
from agent_core.tools.base import ToolContext


class MarkdownTests(unittest.TestCase):
    def test_basic_blocks(self) -> None:
        text = render_markdown(
            "周报",
            [
                {"type": "heading", "level": 2, "text": "进展"},
                {"type": "text", "text": "做完了 A 和 B。"},
                {"type": "list", "items": ["A", "B"]},
                {
                    "type": "table",
                    "header": ["项", "状态"],
                    "rows": [["A", "完成"], ["B", "进行中|未完成"]],
                },
            ],
        )
        self.assertTrue(text.startswith("# 周报\n"))
        self.assertIn("## 进展", text)
        self.assertIn("- A", text)
        self.assertIn("| B | 进行中\\|未完成 |", text)

    def test_heading_level_is_clamped(self) -> None:
        text = render_markdown("", [{"type": "heading", "level": 99, "text": "深"}])
        self.assertIn("###### 深", text)
        text = render_markdown("", [{"type": "heading", "level": 0, "text": "浅"}])
        self.assertIn("# 浅", text)

    def test_bad_inputs_raise(self) -> None:
        with self.assertRaises(ArtifactError):
            render_markdown("t", [{"type": "raw_html", "text": "<script>"}])
        with self.assertRaises(ArtifactError):
            render_markdown("t", "not-an-array")  # type: ignore[arg-type]
        with self.assertRaises(ArtifactError):
            render_markdown("t", [{"type": "heading", "level": True, "text": "x"}])

    def test_output_cap_raises_instead_of_truncating(self) -> None:
        with self.assertRaises(ArtifactError):
            render_markdown("t", [{"type": "text", "text": "x" * 64}], max_chars=32)


class CsvTests(unittest.TestCase):
    def test_quotes_newlines_and_header(self) -> None:
        text = render_csv(
            [["a,b", "第二行\n换行"], [1, 2.5]],
            header=["名称", "值"],
        )
        self.assertTrue(text.startswith("名称,值\n"))
        self.assertIn('"a,b","第二行\n换行"', text)
        self.assertTrue(text.endswith("1,2.5\n"))

    def test_formula_injection_is_neutralised(self) -> None:
        text = render_csv(
            [
                ["=1+1", "  =SUM(A1)", "@cmd", "+1", "\tTAB"],
                ["-1", "-1.5", "-abc", "normal"],
            ]
        )
        self.assertIn("'=1+1", text)
        self.assertIn("'  =SUM(A1)", text)
        self.assertIn("'@cmd", text)
        self.assertIn("'+1", text)
        # 负数保持原样，不能被误伤成文本
        self.assertIn("-1,-1.5,'-abc,normal", text)

    def test_bounds(self) -> None:
        with self.assertRaises(ArtifactError):
            render_csv([[1]], max_rows=0)
        with self.assertRaises(ArtifactError):
            render_csv([[1] * 65])
        with self.assertRaises(ArtifactError):
            render_csv([["x" * 32]], max_cell_chars=16)
        with self.assertRaises(ArtifactError):
            render_csv("not-rows")  # type: ignore[arg-type]
        with self.assertRaises(ArtifactError):
            render_csv([{"not": "a row"}])  # type: ignore[list-item]


class HtmlTests(unittest.TestCase):
    def test_escapes_script_and_ampersand(self) -> None:
        text = render_html(
            "报告 <b>",
            [
                {"type": "text", "text": "<script>alert(1)</script> & 收尾"},
                {"type": "table", "header": ["<x>"], "rows": [["<td>"]]},
            ],
        )
        self.assertIn("<title>报告 &lt;b&gt;</title>", text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; &amp; 收尾", text)
        self.assertIn("<th>&lt;x&gt;</th>", text)
        self.assertNotIn("<script>", text)

    def test_unknown_block_and_cap(self) -> None:
        with self.assertRaises(ArtifactError):
            render_html("t", [{"type": "raw"}])
        with self.assertRaises(ArtifactError):
            render_html("t", [{"type": "text", "text": "x" * 256}], max_chars=64)


class RegistryGateTests(unittest.TestCase):
    def test_absent_by_default_and_present_when_enabled(self) -> None:
        self.assertNotIn("artifact_write", build_default_registry(lsp=False).names())
        self.assertIn(
            "artifact_write",
            build_default_registry(lsp=False, artifacts=True).names(),
        )
        # 子 Agent 恒只读：产物写盘绝不能出现在只读注册表
        self.assertNotIn("artifact_write", build_readonly_registry().names())


class ArtifactWriteToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)

    def _ctx(self, *, enabled: bool = True) -> ToolContext:
        config = replace(
            Config.load(self.ws, audit_enabled=False), artifact_enabled=enabled
        )
        return ToolContext(
            config=config,
            paths=PathGuard(self.ws),
            commands=CommandGuard(self.ws),
            audit=AuditLog(
                config.audit_path, session_id=config.session_id, enabled=False
            ),
        )

    def _run(self, args: dict, *, enabled: bool = True):
        registry = build_default_registry(lsp=False, artifacts=True)
        return registry.execute(self._ctx(enabled=enabled), "artifact_write", args)

    def test_writes_markdown_and_records_change(self) -> None:
        ctx = self._ctx()
        registry = build_default_registry(lsp=False, artifacts=True)
        result = registry.execute(
            ctx,
            "artifact_write",
            {
                "path": "docs/report.md",
                "format": "md",
                "title": "报告",
                "blocks": [{"type": "text", "text": "正文"}],
            },
        )
        self.assertTrue(result.ok, result.content)
        self.assertEqual((self.ws / "docs/report.md").read_text(encoding="utf-8"), "# 报告\n\n正文\n")
        self.assertEqual(result.meta["format"], "md")
        self.assertIn("docs/report.md", ctx.written_files)
        self.assertTrue(ctx.changes, "落盘必须留在会话变更记录里，供 diff / 回退使用")

    def test_overwrite_requires_explicit_flag(self) -> None:
        target = self.ws / "a.csv"
        target.write_text("old\n", encoding="utf-8")
        result = self._run({"path": "a.csv", "format": "csv", "rows": [[1]]})
        self.assertFalse(result.ok)
        self.assertIn("overwrite=true", result.content)
        self.assertEqual(target.read_text(encoding="utf-8"), "old\n")

        result = self._run(
            {"path": "a.csv", "format": "csv", "rows": [[1, 2]], "overwrite": True}
        )
        self.assertTrue(result.ok, result.content)
        self.assertEqual(target.read_text(encoding="utf-8"), "1,2\n")

    def test_path_jail_rejects_escape_and_vibe(self) -> None:
        for path in ("../evil.md", ".vibe/secret.md"):
            with self.subTest(path=path):
                result = self._run(
                    {"path": path, "format": "md", "title": "x", "blocks": []}
                )
                self.assertFalse(result.ok)
                self.assertEqual(result.denied, "path")
                self.assertFalse((self.ws.parent / "evil.md").exists())

    def test_bad_format_and_bad_blocks_fail_without_touching_disk(self) -> None:
        cases = [
            {"path": "x.md", "format": "pdf", "title": "x", "blocks": []},
            {
                "path": "x.md",
                "format": "md",
                "title": "x",
                "blocks": [{"type": "script", "text": "<script>"}],
            },
        ]
        for args in cases:
            with self.subTest(args=args):
                result = self._run(args)
                self.assertFalse(result.ok)
                self.assertFalse((self.ws / "x.md").exists())

    def test_gate_off_handler_refuses_even_if_registered(self) -> None:
        registry = build_default_registry(lsp=False, artifacts=True)
        result = registry.execute(
            self._ctx(enabled=False),
            "artifact_write",
            {"path": "x.md", "format": "md", "title": "x", "blocks": []},
        )
        self.assertFalse(result.ok)
        self.assertIn("VIBE_ARTIFACTS", result.content)
        self.assertFalse((self.ws / "x.md").exists())

    def test_preview_is_text_for_new_and_error_for_existing(self) -> None:
        registry = build_default_registry(lsp=False, artifacts=True)
        spec = registry.get("artifact_write")
        assert spec is not None and spec.previewer is not None
        preview = spec.previewer(
            self._ctx(),
            {"path": "new.md", "format": "md", "title": "T", "blocks": []},
        )
        self.assertEqual(preview.kind, "text")
        self.assertIn("# T", preview.body)

        (self.ws / "old.md").write_text("old\n", encoding="utf-8")
        preview = spec.previewer(
            self._ctx(),
            {"path": "old.md", "format": "md", "title": "T", "blocks": []},
        )
        self.assertEqual(preview.kind, "error")
        self.assertTrue(preview.blocking)


if __name__ == "__main__":
    unittest.main()
