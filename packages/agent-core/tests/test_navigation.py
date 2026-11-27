"""M25 代码导航二期：本地纯函数测试。

覆盖两件事：

1. `fuzzy_score` / `quick_open`：路径模糊匹配的排序与上限；
2. `scan_symbols`：LSP 不支持全仓符号时的本地有界扫描（忽略集、二进制、超大文件）。

这些函数不写盘、不发事件、不起子进程，所以测试只碰临时目录。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core import navigation  # noqa: E402
from agent_core.tools.base import MAX_SCAN_BYTES  # noqa: E402


class FuzzyScoreTests(unittest.TestCase):
    """评分顺序：精确文件名 > 文件名前缀 > 包含 > 路径段前缀 > 子序列。"""

    def test_exact_basename_beats_loose_subsequence(self) -> None:
        exact = navigation.fuzzy_score("app", "src/app.js")
        loose = navigation.fuzzy_score("app", "src/a_p_p.py")
        self.assertIsNotNone(exact)
        self.assertIsNotNone(loose)
        self.assertGreater(exact, loose)

    def test_prefix_beats_middle(self) -> None:
        prefix = navigation.fuzzy_score("app", "src/app.js")
        middle = navigation.fuzzy_score("app", "src/myapp.js")
        self.assertGreater(prefix, middle)

    def test_basename_beats_directory(self) -> None:
        basename = navigation.fuzzy_score("util", "src/util.py")
        directory = navigation.fuzzy_score("util", "util/src/main.py")
        self.assertGreater(basename, directory)

    def test_non_match_returns_none(self) -> None:
        self.assertIsNone(navigation.fuzzy_score("zzz", "src/app.js"))

    def test_empty_query_is_zero(self) -> None:
        self.assertEqual(navigation.fuzzy_score("", "src/app.js"), 0)

    def test_case_insensitive(self) -> None:
        self.assertIsNotNone(navigation.fuzzy_score("APP", "src/application.py"))

    def test_backslash_and_slash_score_the_same(self) -> None:
        self.assertEqual(
            navigation.fuzzy_score("app", "src\\app.js"),
            navigation.fuzzy_score("app", "src/app.js"),
        )


class QuickOpenTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        for rel in (
            "app.js",
            "src/app.py",
            "src/util.py",
            "src/a_p_p.py",
            "node_modules/pkg/index.js",
            ".venv/x.py",
            "docs/readme.md",
        ):
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _paths(self, data: dict) -> list[str]:
        return [item["path"] for item in data["files"]]

    def test_finds_and_ranks_basename_first(self) -> None:
        data = navigation.quick_open(self.root, "app")
        paths = self._paths(data)
        self.assertEqual(paths[0], "app.js")
        self.assertIn("src/app.py", paths)

    def test_ignored_directories_are_skipped(self) -> None:
        paths = self._paths(navigation.quick_open(self.root, ""))
        self.assertNotIn("node_modules/pkg/index.js", paths)
        self.assertNotIn(".venv/x.py", paths)
        self.assertIn("src/app.py", paths)

    def test_empty_query_is_sorted_by_path(self) -> None:
        paths = self._paths(navigation.quick_open(self.root, ""))
        self.assertEqual(paths, sorted(paths))

    def test_limit_reports_truncated(self) -> None:
        data = navigation.quick_open(self.root, "", limit=2)
        self.assertEqual(len(data["files"]), 2)
        self.assertTrue(data["truncated"])

    def test_scan_cap_reports_truncated(self) -> None:
        data = navigation.quick_open(self.root, "", max_files=2)
        self.assertEqual(data["scanned"], 2)
        self.assertTrue(data["truncated"])

    def test_paths_use_forward_slashes(self) -> None:
        paths = self._paths(navigation.quick_open(self.root, "util"))
        self.assertIn("src/util.py", paths)
        self.assertFalse(any("\\" in path for path in paths))


class ScanSymbolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        (self.root / "target.py").write_text(
            "def local_helper():\n    pass\n\nclass LocalThing:\n    pass\n",
            encoding="utf-8",
        )
        (self.root / "web").mkdir()
        (self.root / "web" / "app.js").write_text(
            "function jsHelper() {}\nclass WebThing {}\n", encoding="utf-8"
        )
        (self.root / "notes.md").write_text("def md_helper():\n", encoding="utf-8")
        (self.root / "binary.py").write_bytes(b"def bin_helper():\x00\n")
        (self.root / "node_modules").mkdir()
        (self.root / "node_modules" / "hidden.py").write_text(
            "def hidden_helper():\n", encoding="utf-8"
        )
        (self.root / "huge.py").write_bytes(b"#\n" * (MAX_SCAN_BYTES // 2 + 1))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _names(self, data: dict) -> list[str]:
        return [item["name"] for item in data["symbols"]]

    def test_python_and_javascript_symbols(self) -> None:
        data = navigation.scan_symbols(self.root, "")
        names = self._names(data)
        self.assertIn("local_helper", names)
        self.assertIn("LocalThing", names)
        self.assertIn("jsHelper", names)
        self.assertIn("WebThing", names)

    def test_symbol_shape_is_zero_based_and_labelled(self) -> None:
        data = navigation.scan_symbols(self.root, "local_helper")
        symbol = data["symbols"][0]
        self.assertEqual(symbol["name"], "local_helper")
        self.assertEqual(symbol["kind"], "func")
        self.assertEqual(symbol["kindLabel"], "函数")
        self.assertEqual(symbol["path"], "target.py")
        self.assertEqual(symbol["line"], 0)
        self.assertEqual(symbol["column"], 0)

    def test_query_filters_by_name(self) -> None:
        self.assertEqual(
            self._names(navigation.scan_symbols(self.root, "jsHelper")), ["jsHelper"]
        )

    def test_unsupported_suffix_is_skipped(self) -> None:
        self.assertEqual(self._names(navigation.scan_symbols(self.root, "md_helper")), [])

    def test_binary_file_is_skipped(self) -> None:
        self.assertEqual(self._names(navigation.scan_symbols(self.root, "bin_helper")), [])

    def test_oversize_file_is_skipped(self) -> None:
        data = navigation.scan_symbols(self.root, "huge")
        self.assertEqual(data["symbols"], [])

    def test_ignored_directory_is_skipped(self) -> None:
        self.assertEqual(
            self._names(navigation.scan_symbols(self.root, "hidden_helper")), []
        )

    def test_limit_reports_truncated(self) -> None:
        data = navigation.scan_symbols(self.root, "helper", limit=1)
        self.assertEqual(len(data["symbols"]), 1)
        self.assertTrue(data["truncated"])

    def test_scan_cap_reports_truncated(self) -> None:
        data = navigation.scan_symbols(self.root, "", max_files=1)
        self.assertLessEqual(data["scanned"], 1)
        self.assertTrue(data["truncated"])


if __name__ == "__main__":
    unittest.main()
