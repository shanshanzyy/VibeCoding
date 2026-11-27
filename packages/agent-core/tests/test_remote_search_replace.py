"""远端工作区搜索替换（M24 / ADR-053）测试。

分三层：

1. **核心**：候选发现 + 本地复核、正则降级、替换计划与保真参数；
2. **端点**：`/api/search*` 在远程工作区下透明换臂，预览不写、应用留底、409 不写；
3. **失败路径**：只读连接、越界、中途写失败回滚。

测试替身 `SearchTransport` 在 `FakeTransport`（tests/test_remote.py）之上补了
`grep_files` / `python_search`，并按 `DEFAULT_IGNORED_DIRS`、2 MiB 与 NUL 过滤 ——
这些正是真实远端脚本/grep 会做的筛选，避免测试替身比实现更宽松。
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.errors import SandboxViolation  # noqa: E402
from agent_core.remote.connection import RemoteConnection  # noqa: E402
from agent_core.remote.search import plan_remote_replace, search_workspace  # noqa: E402
from agent_core.remote.workspace import RemoteWorkspace  # noqa: E402
from agent_core.tools.base import DEFAULT_IGNORED_DIRS, MAX_SCAN_BYTES  # noqa: E402
from tests.test_remote import FakeTransport, make_conn  # noqa: E402
from tests.test_remote_workspace import _HostCase  # noqa: E402


class SearchTransport(FakeTransport):
    """补上 M24 的两条候选发现方法，并按真实脚本的同一套规则过滤。"""

    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        super().__init__(files)
        self.fail_write: set[str] = set()
        self.no_python = False

    # ------------------------------------------------------------ capabilities
    def capabilities(self):  # type: ignore[override]
        caps = super().capabilities()
        if not self.no_python:
            return caps
        import dataclasses

        return dataclasses.replace(caps, python_version="")

    # ------------------------------------------------------------ 候选发现
    def _candidates(self, pattern: str, *, path: str, fixed: bool,
                    ignore_case: bool, max_files: int) -> list[str]:
        flags = re.IGNORECASE if ignore_case else 0
        rx = re.compile(re.escape(pattern) if fixed else pattern, flags)
        prefix = path.rstrip("/") + "/"
        found: list[str] = []
        for key, data in sorted(self.files.items()):
            if not key.startswith(prefix):
                continue
            rel = key[len(prefix):]
            if any(part in DEFAULT_IGNORED_DIRS for part in rel.split("/")[:-1]):
                continue
            if len(data) > MAX_SCAN_BYTES or b"\x00" in data[:2048]:
                continue
            if rx.search(data.decode("utf-8", "replace")):
                found.append(key)
                if len(found) >= max_files:
                    break
        return found

    def grep_files(self, pattern: str, *, path: str, fixed: bool = True,
                   ignore_case: bool = False, max_files: int = 2000,
                   timeout: int | None = None) -> list[str]:
        return self._candidates(
            pattern, path=path, fixed=fixed,
            ignore_case=ignore_case, max_files=max_files,
        )

    def python_search(self, pattern: str, *, path: str, ignore_case: bool = False,
                      max_files: int = 2000, timeout: int | None = None) -> list[str]:
        return self._candidates(
            pattern, path=path, fixed=False,
            ignore_case=ignore_case, max_files=max_files,
        )

    # ------------------------------------------------------------ 写入
    def write_bytes(self, path: str, data: bytes, *, mode: str | None = None,
                    timeout: int | None = None) -> dict[str, object]:
        if path in self.fail_write:
            from agent_core.remote.errors import RemoteError

            raise RemoteError("模拟写失败", kind="transport")
        return super().write_bytes(path, data, mode=mode, timeout=timeout)


def _workspace(files: dict[str, bytes], **overrides) -> tuple[RemoteWorkspace, SearchTransport]:
    transport = SearchTransport(files)
    conn = make_conn(allow_write=True, allow_shell=True, **overrides)
    return RemoteWorkspace(conn, transport=transport), transport  # type: ignore[arg-type]


class RemoteSearchCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.files = {
            "/srv/app/alpha.txt": b"hello world\nhello again\n",
            "/srv/app/beta.txt": b"HELLO\n",
            "/srv/app/notes.md": b"Hello there\n",
            "/srv/app/sub/gamma.txt": b"nothing\n",
            "/srv/app/.git/config": b"hello\n",
            "/srv/app/bin.dat": b"hello\x00world",
            "/srv/app/huge.txt": b"x" * (MAX_SCAN_BYTES + 1),
        }
        self.ws, self.transport = _workspace(self.files)

    def test_literal_groups_by_file_with_connection(self) -> None:
        result = search_workspace(self.ws, "hello")
        self.assertTrue(result["ok"])
        self.assertEqual(result["connection"], "devbox")
        self.assertEqual(
            sorted(item["path"] for item in result["files"]),
            ["alpha.txt", "beta.txt", "notes.md"],
        )
        alpha = next(item for item in result["files"] if item["path"] == "alpha.txt")
        self.assertEqual([hit["line"] for hit in alpha["hits"]], [1, 2])
        self.assertEqual(alpha["hits"][0]["column"], 1)

    def test_regex_uses_python_when_available(self) -> None:
        result = search_workspace(self.ws, r"h.llo", regex=True)
        self.assertTrue(result["ok"])
        self.assertNotIn("degraded", result)
        self.assertEqual(result["hits"], 4)

    def test_regex_degrades_without_python(self) -> None:
        self.transport.no_python = True
        result = search_workspace(self.ws, r"h.llo", regex=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["degraded"], "grep-e")

    def test_case_sensitive(self) -> None:
        result = search_workspace(self.ws, "hello", case_sensitive=True)
        self.assertEqual(
            sorted(item["path"] for item in result["files"]),
            ["alpha.txt"],
        )

    def test_glob_filter(self) -> None:
        result = search_workspace(self.ws, "hello", glob="*.txt")
        self.assertEqual(
            sorted(item["path"] for item in result["files"]),
            ["alpha.txt", "beta.txt"],
        )

    def test_skips_ignored_binary_and_oversized(self) -> None:
        result = search_workspace(self.ws, "hello")
        paths = {item["path"] for item in result["files"]}
        self.assertNotIn(".git/config", paths)
        self.assertNotIn("bin.dat", paths)
        self.assertNotIn("huge.txt", paths)

    def test_invalid_regex_and_empty_query(self) -> None:
        bad = search_workspace(self.ws, "(", regex=True)
        self.assertFalse(bad["ok"])
        self.assertIn("非法", bad["reason"])
        empty = search_workspace(self.ws, "")
        self.assertFalse(empty["ok"])

    def test_candidate_truncation(self) -> None:
        result = search_workspace(self.ws, "hello", max_candidates=1)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["files"]), 1)


class RemoteReplaceCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.files = {
            "/srv/app/alpha.txt": b"hello world\nhello again\n",
            "/srv/app/win.txt": b"\xef\xbb\xbfa=1\r\nb=2\r\n",
            "/srv/app/none.txt": b"nothing\n",
            "/srv/app/bin.dat": b"hello\x00world",
        }
        self.ws, self.transport = _workspace(self.files)

    def test_plan_replaces_only_matched_segments(self) -> None:
        plan = plan_remote_replace(self.ws, "alpha.txt", "hello", "hi")
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["hits"], 2)
        self.assertEqual(plan["newText"], "hi world\nhi again\n")
        self.assertEqual(plan["added"], 2)
        self.assertEqual(plan["removed"], 2)
        self.assertIn("-hello world", plan["diff"])
        # 未匹配的文本逐字保留
        self.assertIn("hi again", plan["newText"])

    def test_replacement_backreferences_are_literal(self) -> None:
        plan = plan_remote_replace(self.ws, "alpha.txt", "hello", r"\1")
        self.assertTrue(plan["ok"])
        self.assertIn(r"\1 world", plan["newText"])

    def test_write_preserves_bom_and_crlf(self) -> None:
        plan = plan_remote_replace(self.ws, "win.txt", "b=2", "b=3")
        self.assertTrue(plan["ok"])
        self.ws.write(
            "win.txt",
            plan["newText"],
            newline=plan["newline"],
            encoding=plan["encoding"],
            had_bom=plan["had_bom"],
            trailing_newline=plan["trailingNewline"],
        )
        self.assertEqual(
            self.transport.files["/srv/app/win.txt"],
            b"\xef\xbb\xbfa=1\r\nb=3\r\n",
        )

    def test_no_hits_and_binary_are_rejected(self) -> None:
        none = plan_remote_replace(self.ws, "none.txt", "hello", "hi")
        self.assertFalse(none["ok"])
        self.assertIn("未命中", none["reason"])
        binary = plan_remote_replace(self.ws, "bin.dat", "hello", "hi")
        self.assertFalse(binary["ok"])
        self.assertIn("二进制", binary["reason"])

    def test_escape_is_rejected(self) -> None:
        with self.assertRaises(SandboxViolation):
            plan_remote_replace(self.ws, "../evil.txt", "a", "b")


class RemoteSearchEndpointTests(_HostCase):
    files = {
        "/srv/app/alpha.txt": b"hello world\nhello again\n",
        "/srv/app/beta.txt": b"HELLO\n",
        "/srv/app/a.txt": b"hello\n",
        "/srv/app/b.txt": b"hello\n",
    }

    def setUp(self) -> None:
        super().setUp()
        self.transport = SearchTransport(dict(self.files))
        self._start_host(remote=True, conns=[make_conn(allow_write=True, allow_shell=True)])
        self.expect_status(
            "POST",
            "/api/workspaces/open",
            {"remote": {"connection": "devbox", "sub": ""}},
            code=200,
        )

    def _open_ro_host(self) -> None:
        self.host.shutdown()
        self.transport = SearchTransport(dict(self.files))
        self._start_host(remote=True, conns=[make_conn(allow_write=False, allow_shell=True)])
        self.expect_status(
            "POST",
            "/api/workspaces/open",
            {"remote": {"connection": "devbox", "sub": ""}},
            code=200,
        )

    def test_search_returns_remote_connection(self) -> None:
        body = self.get_json("/api/search?q=hello")
        self.assertTrue(body["ok"])
        self.assertEqual(body["connection"], "devbox")
        self.assertEqual(body["hits"], 5)

    def test_preview_does_not_write(self) -> None:
        before = dict(self.transport.files)
        body = self.expect_status(
            "POST",
            "/api/search/replace/preview",
            {"query": "hello", "replacement": "hi", "files": ["alpha.txt"]},
            code=200,
        )
        self.assertTrue(body["ok"])
        self.assertEqual(body["totalHits"], 2)
        self.assertEqual(body["connection"], "devbox")
        self.assertEqual(self.transport.files, before)

    def test_apply_writes_and_records_change(self) -> None:
        body = self.expect_status(
            "POST",
            "/api/search/replace",
            {
                "query": "hello",
                "replacement": "hi",
                "files": ["alpha.txt"],
                "expectedHits": {"alpha.txt": 2},
            },
            code=200,
        )
        self.assertTrue(body["ok"])
        self.assertEqual(body["changed"], 1)
        self.assertIs(body["checkpoint"], False)
        self.assertEqual(body["checkpointId"], "")
        self.assertTrue(body["backedUp"])
        self.assertEqual(
            self.transport.files["/srv/app/alpha.txt"],
            b"hi world\nhi again\n",
        )
        changes = self.get_json("/api/remote/changes")
        self.assertIn("alpha.txt", [item["rel_path"] for item in changes["changes"]])

    def test_stale_expected_hits_conflicts_without_writing(self) -> None:
        before = self.transport.files["/srv/app/alpha.txt"]
        self.transport.files["/srv/app/alpha.txt"] = b"hello world\nhello hello\n"
        body = self.expect_status(
            "POST",
            "/api/search/replace",
            {
                "query": "hello",
                "replacement": "hi",
                "files": ["alpha.txt"],
                "expectedHits": {"alpha.txt": 2},
            },
            code=409,
        )
        self.assertIn("预览", body["error"])
        self.assertEqual(
            self.transport.files["/srv/app/alpha.txt"],
            b"hello world\nhello hello\n",
        )
        self.assertNotEqual(
            self.transport.files["/srv/app/alpha.txt"], before
        )

    def test_apply_on_read_only_connection_is_rejected(self) -> None:
        self._open_ro_host()
        body = self.expect_status(
            "POST",
            "/api/search/replace",
            {
                "query": "hello",
                "replacement": "hi",
                "files": ["alpha.txt"],
                "expectedHits": {"alpha.txt": 2},
            },
            code=400,
        )
        self.assertIn("allow_write", body["error"])

    def test_escape_is_forbidden(self) -> None:
        self.expect_status(
            "POST",
            "/api/search/replace/preview",
            {"query": "x", "replacement": "y", "files": ["../evil.txt"]},
            code=403,
        )

    def test_mid_write_failure_rolls_back(self) -> None:
        self.transport.fail_write = {"/srv/app/b.txt"}
        body = self.expect_status(
            "POST",
            "/api/search/replace",
            {
                "query": "hello",
                "replacement": "hi",
                "files": ["a.txt", "b.txt"],
                "expectedHits": {"a.txt": 1, "b.txt": 1},
            },
            code=400,
        )
        self.assertIn("已恢复", body["error"])
        self.assertEqual(self.transport.files["/srv/app/a.txt"], b"hello\n")


if __name__ == "__main__":
    unittest.main()
