"""上下文源扩展（M35-E2）测试。

覆盖：
1. 关闭态下 term / web / docs 仍按「不支持的引用类型」降级；
2. 开启后三类 ref 能被解析，且正文进入不可信包裹块；
3. docs 跳过隐藏目录 / 二进制 / 超限文件；
4. 远端前缀如实降级；
5. `/api/run` 的形状校验按门控收紧。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.context import build_refs_prompt, resolve_refs  # noqa: E402
from agent_core.host.server import validate_refs  # noqa: E402
from agent_core.sandbox import PathGuard  # noqa: E402
from agent_core.tools.base import UNTRUSTED_BEGIN  # noqa: E402


class ExtendedRefTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        self.guard = PathGuard(self.ws)
        docs = self.ws / "docs"
        docs.mkdir()
        (docs / "guide.md").write_text("# Guide\nhello\n", encoding="utf-8")
        (docs / "logo.png").write_bytes(b"\x89PNG\x00\x00")
        hidden = docs / ".private"
        hidden.mkdir()
        (hidden / "secret.md").write_text("secret", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_extended_off_rejects_all_three(self) -> None:
        result = resolve_refs(
            self.guard,
            [
                {"type": "term", "value": "t1"},
                {"type": "web", "value": "http://example.com"},
                {"type": "docs", "value": "docs"},
            ],
        )
        self.assertEqual(len(result.errors), 3)
        for message in result.errors:
            self.assertIn("不支持的引用类型", message)

    def test_extended_on_resolves_term_and_web(self) -> None:
        seen: list[str] = []

        def term_resolver(value: str) -> tuple[str, str]:
            seen.append(value)
            return "t1", "line1\nline2"

        def web_fetcher(url: str) -> tuple[str, str]:
            return "example.com/", "<h1>hi</h1>"

        prompt, result = build_refs_prompt(
            self.guard,
            "看看这些",
            [
                {"type": "term", "value": "t1"},
                {"type": "web", "value": "http://example.com"},
            ],
            extended=True,
            term_resolver=term_resolver,
            web_fetcher=web_fetcher,
        )
        self.assertEqual(result.errors, [])
        self.assertEqual(seen, ["t1"])
        self.assertIn("line1", prompt)
        self.assertIn("<h1>hi</h1>", prompt)
        self.assertIn(UNTRUSTED_BEGIN, prompt)

    def test_docs_skips_hidden_and_binary(self) -> None:
        prompt, result = build_refs_prompt(
            self.guard,
            "docs",
            [{"type": "docs", "value": "docs"}],
            extended=True,
            docs_max_files=20,
        )
        self.assertEqual(result.errors, [])
        self.assertIn("guide.md", prompt)
        self.assertIn("hello", prompt)
        self.assertNotIn("logo.png", prompt)
        self.assertNotIn("secret", prompt)

    def test_remote_prefix_degrades(self) -> None:
        result = resolve_refs(
            self.guard,
            [{"type": "docs", "value": "@remote/dev/docs"}],
            extended=True,
        )
        self.assertTrue(result.errors)
        self.assertIn("远端引用只支持 file / folder", result.errors[0])

    def test_validate_refs_gate(self) -> None:
        raw = [{"type": "web", "value": "http://example.com"}]
        with self.assertRaises(ValueError):
            validate_refs(raw)
        self.assertEqual(validate_refs(raw, extended=True)[0]["type"], "web")


if __name__ == "__main__":
    unittest.main()
