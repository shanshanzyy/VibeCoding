"""M22 Git 历史深挖：blame / 文件历史（追改名）/ 修订对比 / 分支拓扑。

覆盖：

1. **blame**：整文件逐行、指定旧修订、未跟踪、二进制、截断、非法修订、非仓库；
2. **file_history**：`--follow` 追改名、分页、空历史、unborn、非法修订、非仓库；
3. **compare**：文件清单与计数、相同修订、未知/非法修订、重命名、截断、非仓库；
4. **graph**：文本行含短 hash、limit、unborn、非仓库；
5. **HTTP**：四条只读端点的 200 / 400 / 403 / 404 与降级；
6. **配置**：`git_blame_chars` / `git_compare_chars` 的默认值与夹紧。

四条端点与四个函数全部只读，**不写审计**（与 M21 的 history/show 同口径）。
所有仓库在 `tempfile` 里现建；本机没装 git 时整组 skip。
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

from agent_core import gitinfo  # noqa: E402
from agent_core.config import Config  # noqa: E402
from agent_core.host.server import HostServer  # noqa: E402
from tests.test_agent_loop import FakeClient  # noqa: E402
from tests.test_git_history import (  # noqa: E402
    GIT,
    GitRepoCase,
    _git,
    _init_repo,
)


# ======================================================================== blame
@unittest.skipIf(GIT is None, "本机没有 git，跳过 Git 集成用例")
class BlameTests(GitRepoCase):
    def test_blame_covers_every_line(self) -> None:
        self._write("a.txt", "alpha\nbeta\ngamma\n")
        head = self._commit_all("one")
        data = gitinfo.blame(self.repo, "a.txt")
        self.assertTrue(data["available"])
        self.assertTrue(data["ok"])
        self.assertEqual([row["line"] for row in data["lines"]], [1, 2, 3])
        self.assertEqual([row["code"] for row in data["lines"]], ["alpha", "beta", "gamma"])
        self.assertEqual(data["lines"][0]["hash"], head)
        self.assertEqual(data["lines"][0]["short"], head[:7])
        self.assertEqual(data["lines"][0]["author"], "Test")
        self.assertIn("T", data["lines"][0]["date"])

    def test_blame_at_older_revision(self) -> None:
        self._write("a.txt", "one\ntwo\n")
        self._commit_all("one")
        self._write("a.txt", "one\nTWO\n")
        self._commit_all("two")
        data = gitinfo.blame(self.repo, "a.txt", ref="HEAD~1")
        self.assertTrue(data["ok"])
        self.assertEqual([row["code"] for row in data["lines"]], ["one", "two"])

    def test_blame_untracked_file_is_degraded(self) -> None:
        self._write("a.txt", "tracked\n")
        self._commit_all("one")
        self._write("fresh.txt", "not committed\n")
        data = gitinfo.blame(self.repo, "fresh.txt")
        self.assertTrue(data["available"])
        self.assertFalse(data["ok"])
        self.assertTrue(data["reason"])
        self.assertEqual(data["lines"], [])

    def test_blame_binary_file_is_degraded(self) -> None:
        (self.repo / "bin.dat").write_bytes(b"\x00\x01\x02\x03")
        self._commit_all("bin")
        data = gitinfo.blame(self.repo, "bin.dat")
        self.assertFalse(data["ok"])
        self.assertTrue(data["reason"])

    def test_blame_truncates_on_char_budget(self) -> None:
        self._write("long.txt", ("x" * 99 + "\n") * 200)
        self._commit_all("long")
        data = gitinfo.blame(self.repo, "long.txt", max_chars=4_096)
        self.assertTrue(data["ok"])
        self.assertTrue(data["truncated"])
        self.assertLessEqual(data["chars"], 4_096)
        self.assertLess(len(data["lines"]), 200)

    def test_blame_rejects_bad_revision(self) -> None:
        self._write("a.txt", "x\n")
        self._commit_all("one")
        data = gitinfo.blame(self.repo, "a.txt", ref="bad..ref")
        self.assertFalse(data["ok"])
        self.assertEqual(data["reason"], "修订号非法")

    def test_blame_non_repo_is_degraded(self) -> None:
        plain = Path(self._tmp.name) / "plain"
        plain.mkdir()
        data = gitinfo.blame(plain, "a.txt")
        self.assertFalse(data["available"])
        self.assertTrue(data["reason"])


# ================================================================= file_history
@unittest.skipIf(GIT is None, "本机没有 git，跳过 Git 集成用例")
class FileHistoryTests(GitRepoCase):
    def _renamed_file(self) -> list[str]:
        self._write("old.txt", "one\n")
        first = self._commit_all("one")
        _git("mv", "old.txt", "new.txt", cwd=self.repo)
        second = self._commit_all("two")
        self._write("new.txt", "one\ntwo\n")
        third = self._commit_all("three")
        return [third, second, first]

    def test_follow_tracks_rename(self) -> None:
        self._renamed_file()
        data = gitinfo.file_history(self.repo, "new.txt", limit=10)
        self.assertTrue(data["available"])
        self.assertTrue(data["follow"])
        self.assertEqual(
            [item["subject"] for item in data["commits"]], ["three", "two", "one"]
        )

    def test_pagination_has_more_and_next_skip(self) -> None:
        self._renamed_file()
        first = gitinfo.file_history(self.repo, "new.txt", limit=2, skip=0)
        self.assertEqual([item["subject"] for item in first["commits"]], ["three", "two"])
        self.assertTrue(first["hasMore"])
        self.assertEqual(first["nextSkip"], 2)

        second = gitinfo.file_history(
            self.repo, "new.txt", limit=2, skip=first["nextSkip"]
        )
        self.assertEqual([item["subject"] for item in second["commits"]], ["one"])
        self.assertFalse(second["hasMore"])

    def test_missing_path_returns_empty(self) -> None:
        self._write("a.txt", "x\n")
        self._commit_all("one")
        data = gitinfo.file_history(self.repo, "never.txt")
        self.assertTrue(data["available"])
        self.assertEqual(data["commits"], [])
        self.assertFalse(data["hasMore"])

    def test_unborn_repo_degrades(self) -> None:
        empty = Path(self._tmp.name) / "empty"
        empty.mkdir()
        _init_repo(empty)
        data = gitinfo.file_history(empty, "a.txt")
        self.assertTrue(data["available"])
        self.assertEqual(data["commits"], [])
        self.assertIn("提交", data["reason"])

    def test_rejects_bad_revision(self) -> None:
        self._write("a.txt", "x\n")
        self._commit_all("one")
        data = gitinfo.file_history(self.repo, "a.txt", ref="bad..ref")
        self.assertEqual(data["reason"], "修订号非法")

    def test_non_repo_is_degraded(self) -> None:
        plain = Path(self._tmp.name) / "plain"
        plain.mkdir()
        data = gitinfo.file_history(plain, "a.txt")
        self.assertFalse(data["available"])


# ==================================================================== compare
@unittest.skipIf(GIT is None, "本机没有 git，跳过 Git 集成用例")
class CompareTests(GitRepoCase):
    def test_files_counts_and_patch(self) -> None:
        self._write("a.txt", "v1\n")
        first = self._commit_all("one")
        self._write("a.txt", "v2\n")
        self._write("b.txt", "b\n")
        second = self._commit_all("two")
        data = gitinfo.compare(self.repo, first, second)
        self.assertTrue(data["ok"])
        self.assertFalse(data["same"])
        self.assertEqual(len(data["files"]), 2)
        self.assertEqual(data["added"], 2)
        self.assertEqual(data["removed"], 1)
        self.assertIn("diff --git", data["patch"])
        self.assertEqual(data["base"]["short"], first[:7])
        self.assertEqual(data["head"]["short"], second[:7])

    def test_same_revision_has_no_patch(self) -> None:
        self._write("a.txt", "v1\n")
        self._commit_all("one")
        data = gitinfo.compare(self.repo, "HEAD", "HEAD")
        self.assertTrue(data["ok"])
        self.assertTrue(data["same"])
        self.assertEqual(data["patch"], "")
        self.assertEqual(data["files"], [])

    def test_unknown_revision(self) -> None:
        self._write("a.txt", "v1\n")
        self._commit_all("one")
        data = gitinfo.compare(self.repo, "HEAD", "0" * 40)
        self.assertFalse(data["ok"])
        self.assertIn("未知修订", data["reason"])

    def test_rejects_bad_revision(self) -> None:
        self._write("a.txt", "v1\n")
        self._commit_all("one")
        data = gitinfo.compare(self.repo, "bad..ref", "HEAD")
        self.assertFalse(data["ok"])
        self.assertEqual(data["reason"], "base 修订号非法")

    def test_rename_is_detected(self) -> None:
        self._write("old.txt", "same\n")
        first = self._commit_all("one")
        _git("mv", "old.txt", "new.txt", cwd=self.repo)
        second = self._commit_all("two")
        data = gitinfo.compare(self.repo, first, second)
        self.assertTrue(data["ok"])
        renamed = [item for item in data["files"] if item["status"] == "R"]
        self.assertEqual(len(renamed), 1)
        self.assertEqual(renamed[0]["oldPath"], "old.txt")
        self.assertEqual(renamed[0]["path"], "new.txt")

    def test_patch_truncates_on_char_budget(self) -> None:
        self._write("a.txt", "v1\n")
        first = self._commit_all("one")
        self._write("a.txt", ("y" * 99 + "\n") * 200)
        second = self._commit_all("two")
        data = gitinfo.compare(self.repo, first, second, max_chars=4_096)
        self.assertTrue(data["ok"])
        self.assertTrue(data["truncated"])
        self.assertLessEqual(len(data["patch"]), 4_096)

    def test_non_repo_is_degraded(self) -> None:
        plain = Path(self._tmp.name) / "plain"
        plain.mkdir()
        data = gitinfo.compare(plain, "HEAD", "HEAD")
        self.assertFalse(data["available"])


# ====================================================================== graph
@unittest.skipIf(GIT is None, "本机没有 git，跳过 Git 集成用例")
class GraphTests(GitRepoCase):
    def test_lines_include_short_hash(self) -> None:
        newest, _, _ = self._three_commits()
        data = gitinfo.graph(self.repo, limit=10)
        self.assertTrue(data["available"])
        self.assertTrue(data["lines"])
        self.assertIn(newest[:7], "\n".join(data["lines"]))

    def test_limit_caps_lines(self) -> None:
        newest, middle, _ = self._three_commits()
        data = gitinfo.graph(self.repo, limit=1)
        joined = "\n".join(data["lines"])
        self.assertIn(newest[:7], joined)
        self.assertNotIn(middle[:7], joined)

    def test_unborn_repo_degrades(self) -> None:
        empty = Path(self._tmp.name) / "empty"
        empty.mkdir()
        _init_repo(empty)
        data = gitinfo.graph(empty)
        self.assertTrue(data["available"])
        self.assertEqual(data["lines"], [])
        self.assertIn("提交", data["reason"])

    def test_non_repo_is_degraded(self) -> None:
        plain = Path(self._tmp.name) / "plain"
        plain.mkdir()
        data = gitinfo.graph(plain)
        self.assertFalse(data["available"])


# ================================================================== HTTP 端点
@unittest.skipIf(GIT is None, "本机没有 git，跳过 Git 集成用例")
class DeepEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self._saved_settings = os.environ.get("VIBE_SETTINGS")
        self._saved_limit = os.environ.get("VIBE_GIT_HISTORY_LIMIT")
        os.environ["VIBE_SETTINGS"] = str(self.root / "settings.json")
        os.environ["VIBE_GIT_HISTORY_LIMIT"] = "10"

        self.ws = self.root / "ws"
        self.ws.mkdir()
        _init_repo(self.ws)
        for index, message in enumerate(("one", "two", "three")):
            (self.ws / f"f{index}.txt").write_text(f"{message}\n", encoding="utf-8")
            _git("add", "-A", cwd=self.ws)
            _git("commit", "-m", message, cwd=self.ws)

        self._hosts: list[HostServer] = []
        self.host = self._build_host(self.ws)
        self.base = f"http://127.0.0.1:{self.host.port}"
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        for host in reversed(self._hosts):
            host.shutdown()
        for key, saved in (
            ("VIBE_SETTINGS", self._saved_settings),
            ("VIBE_GIT_HISTORY_LIMIT", self._saved_limit),
        ):
            if saved is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = saved
        self._tmp.cleanup()

    def _build_host(self, ws: Path) -> HostServer:
        config = Config.load(ws)
        host = HostServer(config, port=0, client=FakeClient([[("list_dir", {})], "好的。"]))
        host.start_background()
        self._hosts.append(host)
        return host

    def _call(self, path: str, *, method: str = "GET", body: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("X-Vibe-Token", self.host.guard.token)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with self._opener.open(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = {"raw": raw}
            return exc.code, parsed

    def test_blame_endpoint_ok(self) -> None:
        status, body = self._call("/api/git/blame?path=f0.txt")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(len(body["lines"]), 1)
        self.assertEqual(body["lines"][0]["code"], "one")

    def test_blame_endpoint_rejects_escape_and_bad_ref(self) -> None:
        status, _body = self._call("/api/git/blame?path=../evil.txt")
        self.assertEqual(status, 403)

        status, body = self._call("/api/git/blame?path=f0.txt&ref=bad..ref")
        self.assertEqual(status, 400)
        self.assertIn("修订号非法", body["error"])

    def test_file_log_endpoint_ok_and_bad_limit(self) -> None:
        status, body = self._call("/api/git/file-log?path=f0.txt")
        self.assertEqual(status, 200)
        self.assertTrue(body["follow"])
        self.assertEqual([item["subject"] for item in body["commits"]], ["one"])

        status, body = self._call("/api/git/file-log?path=f0.txt&limit=abc")
        self.assertEqual(status, 400)
        self.assertIn("limit", body["error"])

    def test_compare_endpoint_ok_and_unknown(self) -> None:
        status, body = self._call("/api/git/compare?base=HEAD~1&head=HEAD")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(len(body["files"]), 1)

        status, body = self._call(f"/api/git/compare?base=HEAD&head={'0' * 40}")
        self.assertEqual(status, 404)
        self.assertIn("error", body)

    def test_compare_endpoint_rejects_missing_arguments(self) -> None:
        status, body = self._call("/api/git/compare?base=HEAD")
        self.assertEqual(status, 400)
        self.assertIn("head", body["error"])

    def test_graph_endpoint_ok_and_bad_limit(self) -> None:
        status, body = self._call("/api/git/graph")
        self.assertEqual(status, 200)
        self.assertTrue(body["lines"])
        self.assertEqual(body["limit"], 10)

        status, body = self._call("/api/git/graph?limit=abc")
        self.assertEqual(status, 400)
        self.assertIn("limit", body["error"])


# ===================================================================== 配置
class ConfigGitDeepLimitsTests(unittest.TestCase):
    KEYS = ("VIBE_GIT_BLAME_CHARS", "VIBE_GIT_COMPARE_CHARS")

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
        self.assertEqual(config.git_blame_chars, 200_000)
        self.assertEqual(config.git_compare_chars, 400_000)

    def test_env_values_are_clamped(self) -> None:
        os.environ["VIBE_GIT_BLAME_CHARS"] = "1"
        os.environ["VIBE_GIT_COMPARE_CHARS"] = "99999999"
        config = Config.load(self.ws)
        self.assertEqual(config.git_blame_chars, 4_096)
        self.assertEqual(config.git_compare_chars, 1_000_000)


if __name__ == "__main__":
    unittest.main()
