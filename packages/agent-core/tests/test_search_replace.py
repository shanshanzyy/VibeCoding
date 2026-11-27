"""M23 全局搜索替换：搜索核心 / 替换核心 / 三条端点 / 配置夹紧。

覆盖：

1. **search_text**：分组与列号、大小写、正则、字面量、上下文、glob、
   二进制与忽略目录、单文件与总量截断、非法表达式、工作区不存在；
2. **plan_replace / apply_replace_text**：字面量替换（`\\1` 不展开）、
   diff 口径、无命中、越界路径、二进制与超大文件、CRLF、非法正则；
3. **HTTP**：搜索 200/400、预览不落盘、越界 403、超文件数 400、
   应用成功、命中数不符 409、缺 expectedHits 400；
4. **配置**：三个新字段的默认值与上下夹紧。

全程零新增审计事件：搜索与预览不写事件，应用逐文件复用 `edit.save`
（`strategy="replace"`）。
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
from agent_core.search import (  # noqa: E402
    MAX_FILE_HITS,
    apply_replace_text,
    compile_query,
    plan_replace,
    search_text,
)
from tests.test_agent_loop import FakeClient  # noqa: E402


# =================================================================== 搜索核心
class SearchCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, rel: str, text: str, newline: str = "\n") -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline=newline)
        return path

    def test_groups_by_file_with_line_and_column(self) -> None:
        self._write("a.txt", "foo bar\nFOO baz\n")
        data = search_text(self.root, "foo")
        self.assertTrue(data["ok"])
        self.assertEqual(data["hits"], 2)
        self.assertEqual([item["path"] for item in data["files"]], ["a.txt"])
        hits = data["files"][0]["hits"]
        self.assertEqual([hit["line"] for hit in hits], [1, 2])
        self.assertEqual([hit["column"] for hit in hits], [1, 1])
        self.assertEqual([hit["match"] for hit in hits], ["foo", "FOO"])

    def test_case_sensitive(self) -> None:
        self._write("a.txt", "foo\nFOO\n")
        data = search_text(self.root, "foo", case_sensitive=True)
        self.assertEqual(data["hits"], 1)
        self.assertEqual(data["files"][0]["hits"][0]["match"], "foo")

    def test_regex_groups(self) -> None:
        self._write("a.txt", "v1 v22\n")
        data = search_text(self.root, r"v\d+", regex=True)
        self.assertEqual(data["hits"], 2)
        self.assertEqual(
            [hit["match"] for hit in data["files"][0]["hits"]], ["v1", "v22"]
        )

    def test_literal_dot_is_not_a_wildcard(self) -> None:
        self._write("a.txt", "a.b axb\n")
        data = search_text(self.root, "a.b")
        self.assertEqual(data["hits"], 1)
        self.assertEqual(data["files"][0]["hits"][0]["match"], "a.b")

    def test_context_lines_and_clamp(self) -> None:
        self._write("a.txt", "\n".join(f"l{i}" for i in range(1, 10)))
        data = search_text(self.root, "l5", context_lines=1)
        hit = data["files"][0]["hits"][0]
        self.assertEqual(hit["before"], ["l4"])
        self.assertEqual(hit["after"], ["l6"])

        data = search_text(self.root, "l5", context_lines=99)
        hit = data["files"][0]["hits"][0]
        self.assertEqual(len(hit["before"]), 4)
        self.assertEqual(len(hit["after"]), 4)

        data = search_text(self.root, "l5", context_lines=-3)
        hit = data["files"][0]["hits"][0]
        self.assertEqual(hit["before"], [])
        self.assertEqual(hit["after"], [])

    def test_glob_filter(self) -> None:
        self._write("a.py", "needle\n")
        self._write("b.txt", "needle\n")
        data = search_text(self.root, "needle", glob="*.py")
        self.assertEqual([item["path"] for item in data["files"]], ["a.py"])
        self.assertEqual(data["filesScanned"], 1)

    def test_skips_binary(self) -> None:
        (self.root / "bin.dat").write_bytes(b"\x00needle")
        self._write("a.txt", "needle\n")
        data = search_text(self.root, "needle")
        self.assertEqual([item["path"] for item in data["files"]], ["a.txt"])
        self.assertEqual(data["filesScanned"], 1)

    def test_skips_ignored_directories(self) -> None:
        self._write(".git/config", "needle\n")
        self._write("a.txt", "needle\n")
        data = search_text(self.root, "needle")
        self.assertEqual([item["path"] for item in data["files"]], ["a.txt"])

    def test_per_file_hit_cap(self) -> None:
        self._write("a.txt", "hit\n" * (MAX_FILE_HITS + 10))
        data = search_text(self.root, "hit", max_results=2_000)
        self.assertEqual(len(data["files"][0]["hits"]), MAX_FILE_HITS)
        self.assertTrue(data["truncated"])

    def test_total_hit_cap(self) -> None:
        self._write("a.txt", "hit\n" * 5)
        self._write("b.txt", "hit\n" * 5)
        data = search_text(self.root, "hit", max_results=3)
        self.assertEqual(data["hits"], 3)
        self.assertEqual(sum(len(f["hits"]) for f in data["files"]), 3)
        self.assertTrue(data["truncated"])

    def test_invalid_regex_and_empty_query(self) -> None:
        pattern, reason = compile_query("(", regex=True)
        self.assertIsNone(pattern)
        self.assertIn("非法", reason)

        self._write("a.txt", "x\n")
        data = search_text(self.root, "(", regex=True)
        self.assertFalse(data["ok"])
        self.assertIn("非法", data["reason"])

        data = search_text(self.root, "")
        self.assertFalse(data["ok"])
        self.assertIn("不能为空", data["reason"])

    def test_missing_root_is_degraded(self) -> None:
        data = search_text(self.root / "nope", "x")
        self.assertFalse(data["ok"])
        self.assertIn("不存在", data["reason"])


# =================================================================== 替换核心
class ReplaceCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, rel: str, text: str, newline: str = "\n") -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline=newline)
        return path

    def test_apply_literal_is_case_insensitive_by_default(self) -> None:
        new_text, hits = apply_replace_text("foo FOO foo", "foo", "bar")
        self.assertEqual(hits, 3)
        self.assertEqual(new_text, "bar bar bar")

    def test_replacement_backreferences_are_literal(self) -> None:
        new_text, hits = apply_replace_text("a1", r"(a)(1)", r"\1$1", regex=True)
        self.assertEqual(hits, 1)
        self.assertEqual(new_text, r"\1$1")

    def test_apply_regex(self) -> None:
        new_text, hits = apply_replace_text("k1 k22", r"k\d+", "<n>", regex=True)
        self.assertEqual(hits, 2)
        self.assertEqual(new_text, "<n> <n>")

    def test_plan_returns_diff_and_counts(self) -> None:
        self._write("a.txt", "foo\nbar\n")
        plan = plan_replace(self.root, "a.txt", "foo", "hi")
        self.assertTrue(plan["ok"])
        self.assertTrue(plan["changed"])
        self.assertEqual(plan["hits"], 1)
        self.assertEqual((plan["added"], plan["removed"]), (1, 1))
        self.assertIn("--- a/a.txt", plan["diff"])
        self.assertIn("+hi", plan["diff"])
        self.assertEqual(plan["newText"], "hi\nbar\n")

    def test_plan_without_hits_is_not_ok(self) -> None:
        self._write("a.txt", "foo\n")
        plan = plan_replace(self.root, "a.txt", "absent", "x")
        self.assertFalse(plan["ok"])
        self.assertFalse(plan["changed"])
        self.assertEqual(plan["hits"], 0)
        self.assertIn("未命中", plan["reason"])

    def test_plan_rejects_escape_and_absolute(self) -> None:
        (self.root.parent / "outside.txt").write_text("foo\n", encoding="utf-8")
        for rel in ("../outside.txt", str(self.root / "abs.txt")):
            plan = plan_replace(self.root, rel, "foo", "x")
            self.assertFalse(plan["ok"])
            self.assertIn("工作区", plan["reason"])

    def test_plan_skips_binary_and_oversized(self) -> None:
        (self.root / "bin.dat").write_bytes(b"\x00foo")
        plan = plan_replace(self.root, "bin.dat", "foo", "x")
        self.assertFalse(plan["ok"])
        self.assertIn("二进制", plan["reason"])

        big = self.root / "big.txt"
        big.write_bytes(b"x" * (2 * 1024 * 1024 + 1))
        plan = plan_replace(self.root, "big.txt", "x", "y")
        self.assertFalse(plan["ok"])
        self.assertIn("MiB", plan["reason"])

    def test_plan_invalid_regex(self) -> None:
        self._write("a.txt", "foo\n")
        plan = plan_replace(self.root, "a.txt", "(", "x", regex=True)
        self.assertFalse(plan["ok"])
        self.assertIn("非法", plan["reason"])

    def test_plan_does_not_write_and_handles_crlf(self) -> None:
        path = self._write("a.txt", "foo\r\nbar\r\n", newline="")
        before = path.read_bytes()
        plan = plan_replace(self.root, "a.txt", "foo", "hi")
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["oldText"], "foo\nbar\n")
        self.assertEqual(plan["newText"], "hi\nbar\n")
        self.assertEqual(path.read_bytes(), before)


# ====================================================================== 端点
class SearchEndpointTests(unittest.TestCase):
    KEYS = (
        "VIBE_SETTINGS",
        "VIBE_REPLACE_MAX_FILES",
        "VIBE_SEARCH_MAX_RESULTS",
        "VIBE_SEARCH_CONTEXT_LINES",
        "VIBE_ALLOW_WRITE",
    )

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self._saved = {key: os.environ.get(key) for key in self.KEYS}
        for key in self.KEYS:
            os.environ.pop(key, None)
        os.environ["VIBE_SETTINGS"] = str(self.root / "settings.json")
        os.environ["VIBE_REPLACE_MAX_FILES"] = "2"   # 便于用 3 个文件验上限

        self.ws = self.root / "ws"
        self.ws.mkdir()
        (self.ws / "alpha.txt").write_text("hello world\nhello again\n", encoding="utf-8")
        (self.ws / "beta.txt").write_text("HELLO\n", encoding="utf-8")
        (self.ws / "gamma.txt").write_text("nothing\n", encoding="utf-8")

        self.host = HostServer(
            Config.load(self.ws),
            port=0,
            client=FakeClient([[("list_dir", {})], "好的。"]),
        )
        self.host.start_background()
        self.base = f"http://127.0.0.1:{self.host.port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        self.host.shutdown()
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def _call(self, path: str, *, method: str = "GET", body: dict | None = None, base: str | None = None, token: str | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request((base or self.base) + path, data=data, method=method)
        request.add_header("X-Vibe-Token", token or self.host.guard.token)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with self.opener.open(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = {"raw": raw}
            return exc.code, parsed

    def test_search_endpoint_ok(self) -> None:
        status, body = self._call("/api/search?q=hello")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["hits"], 3)
        self.assertEqual(
            sorted(item["path"] for item in body["files"]), ["alpha.txt", "beta.txt"]
        )

    def test_search_endpoint_invalid_regex(self) -> None:
        status, body = self._call("/api/search?q=%28&regex=1")
        self.assertEqual(status, 400)
        self.assertIn("非法", body["error"])

    def test_search_endpoint_bad_limit(self) -> None:
        status, body = self._call("/api/search?q=hello&limit=abc")
        self.assertEqual(status, 400)
        self.assertIn("limit", body["error"])

    def test_preview_ok_without_writing(self) -> None:
        status, body = self._call(
            "/api/search/replace/preview",
            method="POST",
            body={"query": "hello", "replacement": "hi", "files": ["alpha.txt"]},
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["totalHits"], 2)
        self.assertEqual(body["files"][0]["expectedHits"], 2)
        self.assertEqual((body["files"][0]["added"], body["files"][0]["removed"]), (2, 2))
        self.assertIn("hello", (self.ws / "alpha.txt").read_text(encoding="utf-8"))

    def test_preview_rejects_escape(self) -> None:
        status, _body = self._call(
            "/api/search/replace/preview",
            method="POST",
            body={"query": "x", "replacement": "y", "files": ["../evil.txt"]},
        )
        self.assertEqual(status, 403)

    def test_preview_rejects_too_many_files(self) -> None:
        status, body = self._call(
            "/api/search/replace/preview",
            method="POST",
            body={
                "query": "hello",
                "replacement": "hi",
                "files": ["alpha.txt", "beta.txt", "gamma.txt"],
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("最多替换", body["error"])

    def test_apply_ok_writes_files(self) -> None:
        status, body = self._call(
            "/api/search/replace",
            method="POST",
            body={
                "query": "hello",
                "replacement": "hi",
                "files": ["alpha.txt"],
                "expectedHits": {"alpha.txt": 2},
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["changed"], 1)
        self.assertEqual(body["files"][0]["hits"], 2)
        self.assertEqual(
            (self.ws / "alpha.txt").read_text(encoding="utf-8"),
            "hi world\nhi again\n",
        )

    def test_apply_stale_expected_hits_conflicts(self) -> None:
        status, body = self._call(
            "/api/search/replace",
            method="POST",
            body={
                "query": "hello",
                "replacement": "hi",
                "files": ["alpha.txt"],
                "expectedHits": {"alpha.txt": 99},
            },
        )
        self.assertEqual(status, 409)
        self.assertIn("不一致", body["error"])
        self.assertIn("hello", (self.ws / "alpha.txt").read_text(encoding="utf-8"))

    def test_apply_missing_expected_hits(self) -> None:
        status, body = self._call(
            "/api/search/replace",
            method="POST",
            body={"query": "hello", "replacement": "hi", "files": ["alpha.txt"]},
        )
        self.assertEqual(status, 400)
        self.assertIn("期望命中数", body["error"])

    def test_apply_read_only_workspace_is_rejected(self) -> None:
        os.environ["VIBE_ALLOW_WRITE"] = "0"
        host = HostServer(
            Config.load(self.ws),
            port=0,
            client=FakeClient([[("list_dir", {})], "好的。"]),
        )
        host.start_background()
        try:
            status, body = self._call(
                "/api/search/replace",
                method="POST",
                base=f"http://127.0.0.1:{host.port}",
                token=host.guard.token,
                body={
                    "query": "hello",
                    "replacement": "hi",
                    "files": ["alpha.txt"],
                    "expectedHits": {"alpha.txt": 2},
                },
            )
        finally:
            host.shutdown()
        # 与既有 /api/edit/save 同口径：allow_write=false 是 400（ValueError），不是越界 403。
        self.assertEqual(status, 400)
        self.assertIn("写入被禁用", body["error"])
        self.assertIn("hello", (self.ws / "alpha.txt").read_text(encoding="utf-8"))


# ===================================================================== 配置
class ConfigSearchTests(unittest.TestCase):
    KEYS = (
        "VIBE_SEARCH_MAX_RESULTS",
        "VIBE_SEARCH_CONTEXT_LINES",
        "VIBE_REPLACE_MAX_FILES",
    )

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name) / "ws"
        self.ws.mkdir()
        self._saved = {key: os.environ.pop(key, None) for key in self.KEYS}
        self._saved_settings = os.environ.get("VIBE_SETTINGS")
        os.environ["VIBE_SETTINGS"] = str(Path(self._tmp.name) / "settings.json")

    def tearDown(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if self._saved_settings is None:
            os.environ.pop("VIBE_SETTINGS", None)
        else:
            os.environ["VIBE_SETTINGS"] = self._saved_settings
        self._tmp.cleanup()

    def test_defaults(self) -> None:
        config = Config.load(self.ws)
        self.assertEqual(config.search_max_results, 200)
        self.assertEqual(config.search_context_lines, 2)
        self.assertEqual(config.replace_max_files, 50)

    def test_max_results_are_clamped(self) -> None:
        os.environ["VIBE_SEARCH_MAX_RESULTS"] = "0"
        self.assertEqual(Config.load(self.ws).search_max_results, 1)
        os.environ["VIBE_SEARCH_MAX_RESULTS"] = "999999"
        self.assertEqual(Config.load(self.ws).search_max_results, 2_000)

    def test_context_lines_are_clamped(self) -> None:
        os.environ["VIBE_SEARCH_CONTEXT_LINES"] = "-5"
        self.assertEqual(Config.load(self.ws).search_context_lines, 0)
        os.environ["VIBE_SEARCH_CONTEXT_LINES"] = "99"
        self.assertEqual(Config.load(self.ws).search_context_lines, 5)

    def test_replace_max_files_are_clamped(self) -> None:
        os.environ["VIBE_REPLACE_MAX_FILES"] = "0"
        self.assertEqual(Config.load(self.ws).replace_max_files, 1)
        os.environ["VIBE_REPLACE_MAX_FILES"] = "9999"
        self.assertEqual(Config.load(self.ws).replace_max_files, 500)


if __name__ == "__main__":
    unittest.main()
