"""零依赖守卫（M35-H4）的用例。

守卫脚本在仓库根的 `scripts/check_zero_deps.py`；这里按路径加载它，
验证「真实仓库通过」以及「第三方 import / npm 依赖会被拦住」。
"""

from __future__ import annotations

import importlib.util
import json
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "check_zero_deps.py"


def _load_guard():
    spec = importlib.util.spec_from_file_location("check_zero_deps", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class ZeroDependencyGuardTests(unittest.TestCase):
    def setUp(self):
        self.guard = _load_guard()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, relative: str, content: str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(content), encoding="utf-8")
        return path

    def test_repository_is_zero_dependency(self):
        """当前仓库基线必须通过 —— 否则新增依赖的第一步就红。"""
        self.assertEqual(self.guard.check_repository(REPO_ROOT), [])

    def test_detects_third_party_python_import(self):
        self.write(
            "packages/demo/demo_pkg/a.py",
            """
            import requests
            """,
        )
        problems = self.guard.check_python_imports(self.root)
        self.assertEqual(len(problems), 1)
        self.assertIn("requests", problems[0])
        self.assertIn("packages/demo/demo_pkg/a.py", problems[0])

    def test_allows_stdlib_and_first_party(self):
        self.write(
            "packages/demo/demo_pkg/a.py",
            """
            import json
            import demo_pkg.b
            from . import b
            """,
        )
        self.write("packages/demo/demo_pkg/b.py", "")
        self.assertEqual(self.guard.check_python_imports(self.root), [])

    def test_allows_registered_optional_import(self):
        """tiktoken 是显式登记的可选加速器，必须保持 try 内导入。"""
        self.write(
            "packages/demo/demo_pkg/a.py",
            """
            import tiktoken
            """,
        )
        self.assertEqual(self.guard.check_python_imports(self.root), [])

    def test_detects_npm_dependency(self):
        self.write(
            "apps/desktop/package.json",
            json.dumps(
                {"devDependencies": {"electron": "^30.0.0", "lodash": "^4.17.21"}}
            ),
        )
        problems = self.guard.check_node_dependencies(self.root)
        self.assertEqual(len(problems), 1)
        self.assertIn("lodash", problems[0])
        self.assertIn("devDependencies", problems[0])


if __name__ == "__main__":
    unittest.main()
